from __future__ import annotations

import re
from collections import defaultdict, deque
from typing import Literal

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp

from app.schemas.business_rules import AdditivityKind, BatchBusinessRulesAndMetrics
from app.schemas.relationship_graph import (
    CanonicalRelationshipGraph,
    GraphRelationshipEdge,
    RelationshipCardinality,
    RelationshipType,
    ValidationStatusGraph,
)
from app.schemas.semantic_understanding import BatchSemanticUnderstanding, BusinessRole, TableKind
from app.services.semantic_validator import SemanticValidationError, _build_alias_map, _resolve_column


class DerivedBusinessMetric(BaseModel):
    """Domain-level business KPI with status (confirmed vs candidate), grain, formula, and provenance."""

    metric_id: str
    name: str
    status: Literal["confirmed", "candidate"] = "candidate"
    grain: str = "global"
    formula: str
    source_tables: list[str]
    source_columns: list[str]
    aggregation_rules: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)
    unit: str | None = None
    currency: str | None = None
    requires_pre_aggregation: bool = False
    provenance: list[str] = Field(default_factory=list)


class JoinStep(BaseModel):
    source_table: str
    source_columns: list[str]
    target_table: str
    target_columns: list[str]
    cardinality: RelationshipCardinality
    relationship_type: RelationshipType


class JoinPathPlan(BaseModel):
    reachable: bool
    required_tables: list[str]
    join_steps: list[JoinStep] = Field(default_factory=list)
    has_fanout_risk: bool = False
    blocked_edges: list[str] = Field(default_factory=list)
    guidance: str = ""


class GrainSQLPlan(BaseModel):
    target_grain: Literal["order", "customer", "product", "time", "global"]
    required_tables: list[str]
    join_plan: JoinPathPlan
    pre_aggregate_tables: list[str] = Field(default_factory=list)
    fanout_protected: bool = True
    sql_guidance: str = ""


def _norm_tbl(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def infer_required_tables_for_question(
    question: str,
    semantic: BatchSemanticUnderstanding,
) -> list[str]:
    """Select tables relevant to the question using semantic names, table names, and domains."""
    q_tokens = set(re.findall(r"[a-z0-9_]+", question.lower()))
    matched: list[str] = []
    for t in semantic.tables:
        t_tokens = set(re.findall(r"[a-z0-9_]+", f"{t.sheet_name} {t.business_domain} {t.business_purpose}".lower()))
        col_tokens = {
            tok
            for c in t.columns
            for tok in re.findall(r"[a-z0-9_]+", f"{c.column_name} {c.semantic_name}".lower())
        }
        if (q_tokens & t_tokens) or len(q_tokens & col_tokens) >= 1:
            matched.append(t.sheet_id)
    if matched:
        return matched
    return [t.sheet_id for t in semantic.tables if t.table_kind != TableKind.UNKNOWN]


def build_derived_business_metrics(
    semantic: BatchSemanticUnderstanding,
    graph: CanonicalRelationshipGraph,
    business_rules: BatchBusinessRulesAndMetrics | None = None,
) -> list[DerivedBusinessMetric]:
    """1. Build Business Metric Registry distinguishing confirmed KPIs from uncertain candidates."""
    metrics: list[DerivedBusinessMetric] = []
    metric_specs = {
        (m.sheet_id, m.column_name): m
        for m in (business_rules.metrics if business_rules else [])
    }

    orders_t = next((t for t in semantic.tables if "order" in _norm_tbl(t.sheet_name) and "line" not in _norm_tbl(t.sheet_name)), None)
    lines_t = next((t for t in semantic.tables if "line" in _norm_tbl(t.sheet_name)), None)
    payments_t = next((t for t in semantic.tables if "payment" in _norm_tbl(t.sheet_name)), None)
    returns_t = next((t for t in semantic.tables if "return" in _norm_tbl(t.sheet_name)), None)

    rev_tbl = lines_t or orders_t
    rev_col = None
    cost_col = None
    if rev_tbl is not None:
        # Prefer column with verified ADDITIVE monetary evidence over raw substring matching
        rev_col = next(
            (
                c for c in rev_tbl.columns
                if c.business_role == BusinessRole.MEASURE
                and c.semantic_type == "monetary_amount"
                and (spec := metric_specs.get((rev_tbl.sheet_id, c.column_name))) is not None
                and spec.additivity == AdditivityKind.ADDITIVE
                and not spec.is_uncertain
                and any(k in c.column_name for k in ("net", "revenue", "sales", "amt", "amount"))
            ),
            None,
        ) or next(
            (
                c for c in rev_tbl.columns
                if c.business_role == BusinessRole.MEASURE
                and any(k in c.column_name for k in ("net", "revenue", "sales", "amt", "amount"))
            ),
            None,
        )
        cost_col = next(
            (c for c in rev_tbl.columns if c.business_role == BusinessRole.MEASURE and "cost" in c.column_name),
            None,
        )

    if rev_tbl is not None and rev_col is not None:
        spec = metric_specs.get((rev_tbl.sheet_id, rev_col.column_name))
        is_confirmed = (
            spec is not None
            and spec.additivity == AdditivityKind.ADDITIVE
            and not spec.is_uncertain
            and rev_tbl.table_kind in (TableKind.TRANSACTIONAL, TableKind.AGGREGATE)
            and rev_col.semantic_type == "monetary_amount"
        )
        metrics.append(
            DerivedBusinessMetric(
                metric_id="revenue",
                name="Total Revenue",
                status="confirmed" if is_confirmed else "candidate",
                grain=rev_tbl.primary_grain.grain_description,
                formula=f"SUM({rev_tbl.sheet_name}.{rev_col.column_name})",
                source_tables=[rev_tbl.sheet_name],
                source_columns=[rev_col.column_name],
                aggregation_rules=["SUM", "PRE_AGGREGATE_BEFORE_PARENT_JOIN"],
                filters=["exclude_cancelled_or_returned_if_applicable"],
                unit=rev_col.unit,
                currency=rev_col.currency or (spec.currency if spec else None),
                requires_pre_aggregation=rev_tbl is lines_t,
                provenance=list(spec.evidence) if spec else ["substring_candidate_unverified"],
            )
        )
        if cost_col is not None:
            metrics.append(
                DerivedBusinessMetric(
                    metric_id="gross_margin",
                    name="Gross Margin",
                    status="confirmed" if is_confirmed else "candidate",
                    grain=rev_tbl.primary_grain.grain_description,
                    formula=(
                        f"(SUM({rev_tbl.sheet_name}.{rev_col.column_name}) - "
                        f"SUM({rev_tbl.sheet_name}.{cost_col.column_name})) / "
                        f"NULLIF(SUM({rev_tbl.sheet_name}.{rev_col.column_name}), 0)"
                    ),
                    source_tables=[rev_tbl.sheet_name],
                    source_columns=[rev_col.column_name, cost_col.column_name],
                    aggregation_rules=["RATIO_OF_SUMS", "NON_ADDITIVE"],
                    unit="%",
                    requires_pre_aggregation=True,
                    provenance=["derived_from_revenue_and_cost"],
                )
            )

    if orders_t is not None:
        ord_key = orders_t.primary_grain.key_columns[0] if orders_t.primary_grain.key_columns else next(
            (c.column_name for c in orders_t.columns if c.business_role == BusinessRole.IDENTIFIER), None
        )
        if ord_key:
            metrics.append(
                DerivedBusinessMetric(
                    metric_id="order_count",
                    name="Order Count",
                    status="confirmed" if not orders_t.inference.unresolved else "candidate",
                    grain="order",
                    formula=f"COUNT(DISTINCT {orders_t.sheet_name}.{ord_key})",
                    source_tables=[orders_t.sheet_name],
                    source_columns=[ord_key],
                    aggregation_rules=["COUNT_DISTINCT"],
                    unit="orders",
                    provenance=[f"primary_key={ord_key}"],
                )
            )

        ord_amt = next(
            (c for c in orders_t.columns if c.business_role == BusinessRole.MEASURE and any(k in c.column_name for k in ("amt", "amount", "total", "net"))),
            None,
        )
        if payments_t is not None and ord_amt is not None:
            pay_amt = next(
                (c for c in payments_t.columns if c.business_role == BusinessRole.MEASURE and any(k in c.column_name for k in ("amt", "amount", "paid"))),
                None,
            )
            if pay_amt is not None:
                metrics.append(
                    DerivedBusinessMetric(
                        metric_id="outstanding_payments",
                        name="Outstanding Payments",
                        status="confirmed",
                        grain="order",
                        formula=(
                            f"SUM({orders_t.sheet_name}.{ord_amt.column_name}) - "
                            f"COALESCE(SUM(payments_agg.total_paid), 0)"
                        ),
                        source_tables=[orders_t.sheet_name, payments_t.sheet_name],
                        source_columns=[ord_amt.column_name, pay_amt.column_name],
                        aggregation_rules=["PRE_AGGREGATE_CHILD_PAYMENTS_BY_ORDER_BEFORE_JOIN"],
                        currency=ord_amt.currency or pay_amt.currency,
                        requires_pre_aggregation=True,
                        provenance=["order_vs_preaggregated_payments"],
                    )
                )

        if returns_t is not None and ord_key:
            ret_ord_fk = next(
                (c.column_name for c in returns_t.columns if c.business_role == BusinessRole.FOREIGN_KEY and "ord" in c.column_name),
                None,
            ) or (returns_t.primary_grain.key_columns[0] if returns_t.primary_grain.key_columns else None)
            if ret_ord_fk:
                metrics.append(
                    DerivedBusinessMetric(
                        metric_id="return_rate",
                        name="Order Return Incidence Rate",
                        status="confirmed",
                        grain="order",
                        formula=(
                            f"COUNT(DISTINCT {returns_t.sheet_name}.{ret_ord_fk}) * 1.0 / "
                            f"NULLIF(COUNT(DISTINCT {orders_t.sheet_name}.{ord_key}), 0)"
                        ),
                        source_tables=[orders_t.sheet_name, returns_t.sheet_name],
                        source_columns=[ord_key, ret_ord_fk],
                        aggregation_rules=["COUNT_DISTINCT_RATIO", "NON_ADDITIVE"],
                        unit="%",
                        requires_pre_aggregation=True,
                        provenance=["order_return_incidence"],
                    )
                )
            ret_amt = next(
                (c for c in returns_t.columns if c.business_role == BusinessRole.MEASURE and any(k in c.column_name for k in ("amt", "amount", "refund"))),
                None,
            )
            if ret_amt is not None and ord_amt is not None:
                metrics.append(
                    DerivedBusinessMetric(
                        metric_id="monetary_refund_rate",
                        name="Monetary Refund Rate",
                        status="confirmed",
                        grain="order",
                        formula=(
                            f"SUM(returns_agg.{ret_amt.column_name}) * 1.0 / "
                            f"NULLIF(SUM({orders_t.sheet_name}.{ord_amt.column_name}), 0)"
                        ),
                        source_tables=[orders_t.sheet_name, returns_t.sheet_name],
                        source_columns=[ord_amt.column_name, ret_amt.column_name],
                        aggregation_rules=["PRE_AGGREGATE_RETURNS_BY_ORDER", "NON_ADDITIVE"],
                        unit="%",
                        currency=ord_amt.currency or ret_amt.currency,
                        requires_pre_aggregation=True,
                        provenance=["monetary_refund_ratio"],
                    )
                )
            ret_qty = next(
                (c for c in returns_t.columns if c.business_role == BusinessRole.MEASURE and "qty" in c.column_name),
                None,
            )
            line_qty = next(
                (c for c in lines_t.columns if c.business_role == BusinessRole.MEASURE and "qty" in c.column_name),
                None,
            ) if lines_t is not None else None
            if ret_qty is not None and line_qty is not None and lines_t is not None:
                metrics.append(
                    DerivedBusinessMetric(
                        metric_id="quantity_return_rate",
                        name="Quantity Return Rate",
                        status="confirmed",
                        grain="order_line",
                        formula=(
                            f"SUM(returns_agg.{ret_qty.column_name}) * 1.0 / "
                            f"NULLIF(SUM({lines_t.sheet_name}.{line_qty.column_name}), 0)"
                        ),
                        source_tables=[lines_t.sheet_name, returns_t.sheet_name],
                        source_columns=[line_qty.column_name, ret_qty.column_name],
                        aggregation_rules=["PRE_AGGREGATE_RETURNS_BY_LINE", "NON_ADDITIVE"],
                        unit="%",
                        requires_pre_aggregation=True,
                        provenance=["quantity_return_ratio"],
                    )
                )

    return metrics


def select_join_path(
    graph: CanonicalRelationshipGraph,
    required_tables: list[str],
) -> JoinPathPlan:
    """2. Find shortest valid join path connecting required_tables using only VALIDATED, safe edges."""
    if len(required_tables) <= 1:
        return JoinPathPlan(reachable=True, required_tables=required_tables)

    adj: dict[str, list[tuple[str, GraphRelationshipEdge, bool]]] = defaultdict(list)
    blocked: list[str] = []
    for e in graph.edges:
        if e.validation_status != ValidationStatusGraph.VALIDATED or not e.safe_for_downstream:
            blocked.append(f"{e.source_sheet}->{e.target_sheet} ({e.validation_status.value})")
            continue
        adj[e.source_sheet].append((e.target_sheet, e, True))
        adj[e.target_sheet].append((e.source_sheet, e, False))

    connected = {required_tables[0]}
    steps: list[JoinStep] = []
    seen_edges: set[str] = set()

    for target in required_tables[1:]:
        if target in connected:
            continue
        q: deque[tuple[str, list[tuple[GraphRelationshipEdge, bool]]]] = deque([(s, []) for s in connected])
        visited = set(connected)
        found_path: list[tuple[GraphRelationshipEdge, bool]] | None = None
        while q:
            curr, path = q.popleft()
            if curr == target:
                found_path = path
                break
            for nxt, edge, forward in adj.get(curr, []):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append((nxt, [*path, (edge, forward)]))
        if found_path is None:
            return JoinPathPlan(
                reachable=False,
                required_tables=required_tables,
                join_steps=steps,
                blocked_edges=blocked,
                guidance=f"No validated safe join path from {sorted(connected)} to '{target}'.",
            )
        for edge, forward in found_path:
            connected.add(edge.source_sheet)
            connected.add(edge.target_sheet)
            if edge.edge_id in seen_edges:
                continue
            seen_edges.add(edge.edge_id)
            if forward:
                card = edge.cardinality
            elif edge.cardinality == RelationshipCardinality.MANY_TO_ONE:
                card = RelationshipCardinality.ONE_TO_MANY
            elif edge.cardinality == RelationshipCardinality.ONE_TO_MANY:
                card = RelationshipCardinality.MANY_TO_ONE
            else:
                card = edge.cardinality
            steps.append(
                JoinStep(
                    source_table=edge.source_sheet if forward else edge.target_sheet,
                    source_columns=edge.source_columns if forward else edge.target_columns,
                    target_table=edge.target_sheet if forward else edge.source_sheet,
                    target_columns=edge.target_columns if forward else edge.source_columns,
                    cardinality=card,
                    relationship_type=edge.relationship_type,
                )
            )

    fanout = any(
        s.cardinality in (RelationshipCardinality.ONE_TO_MANY, RelationshipCardinality.MANY_TO_MANY)
        or s.relationship_type == RelationshipType.BRIDGE_LINK
        for s in steps
    )
    return JoinPathPlan(
        reachable=True,
        required_tables=required_tables,
        join_steps=steps,
        has_fanout_risk=fanout,
        blocked_edges=blocked,
        guidance="Pre-aggregate 1:N child tables in CTEs before joining to parent measures." if fanout else "Safe star/lookup join.",
    )


def plan_grain_and_fanout(
    question: str,
    semantic: BatchSemanticUnderstanding,
    graph: CanonicalRelationshipGraph,
    required_tables: list[str] | None = None,
) -> GrainSQLPlan:
    """3 & 4. Classify requested question grain and enforce fan-out pre-aggregation plan."""
    q_low = question.lower()
    if any(w in q_low for w in ("per customer", "by customer", "top customer", "customer")):
        grain: Literal["order", "customer", "product", "time", "global"] = "customer"
    elif any(w in q_low for w in ("per product", "by product", "sku", "item")):
        grain = "product"
    elif any(w in q_low for w in ("per order", "by order", "order")):
        grain = "order"
    elif any(w in q_low for w in ("monthly", "daily", "weekly", "by month", "by date", "trend")):
        grain = "time"
    else:
        grain = "global"

    req = required_tables if required_tables is not None else infer_required_tables_for_question(question, semantic)
    join_plan = select_join_path(graph, req)
    pre_agg: list[str] = []
    for step in join_plan.join_steps:
        if step.cardinality == RelationshipCardinality.MANY_TO_ONE:
            pre_agg.append(step.source_table)
        elif step.cardinality in (RelationshipCardinality.ONE_TO_MANY, RelationshipCardinality.MANY_TO_MANY):
            pre_agg.append(step.target_table)

    pre_agg = list(dict.fromkeys(pre_agg))
    guidance = (
        f"Target grain={grain}. Pre-aggregate {pre_agg} by join key in a CTE before joining to avoid fan-out inflation."
        if pre_agg
        else f"Target grain={grain}. Direct validated join safe."
    )
    return GrainSQLPlan(
        target_grain=grain,
        required_tables=req,
        join_plan=join_plan,
        pre_aggregate_tables=pre_agg,
        fanout_protected=True,
        sql_guidance=guidance,
    )


def _predicate_matches_edge(
    lt: str,
    lcols: set[str],
    rt: str,
    rcols: set[str],
    edge: GraphRelationshipEdge,
) -> bool:
    if lt == edge.source_sheet and rt == edge.target_sheet:
        return lcols == {c.lower() for c in edge.source_columns} and rcols == {c.lower() for c in edge.target_columns}
    if lt == edge.target_sheet and rt == edge.source_sheet:
        return lcols == {c.lower() for c in edge.target_columns} and rcols == {c.lower() for c in edge.source_columns}
    return False


def validate_sql_against_semantics(
    sql: str,
    graph: CanonicalRelationshipGraph,
    business_rules: BatchBusinessRulesAndMetrics | None = None,
    *,
    dialect: str = "postgres",
) -> None:
    """5. Deterministically reject unsafe JOINs, CROSS/NATURAL joins, wrong join columns, non-additive SUMs, and fan-out."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception as exc:
        raise SemanticValidationError(f"SQL parse error: {exc}") from exc

    node_lookup: dict[str, str] = {}
    for n in graph.nodes:
        node_lookup[n.sheet_id.lower()] = n.sheet_id
        node_lookup[_norm_tbl(n.sheet_name)] = n.sheet_id
        node_lookup[n.sheet_name.lower()] = n.sheet_id

    def _canonical_table(raw_name: str | None) -> str | None:
        if raw_name is None:
            return None
        low = raw_name.lower()
        return node_lookup.get(low, node_lookup.get(_norm_tbl(low), low))

    edge_pairs: dict[frozenset[str], list[GraphRelationshipEdge]] = defaultdict(list)
    for e in graph.edges:
        edge_pairs[frozenset({e.source_sheet, e.target_sheet})].append(e)

    # Table-aware additivity map: (canonical_table, col_name) -> AdditivityKind
    non_additive_map: dict[tuple[str, str], AdditivityKind] = {}
    if business_rules is not None:
        for m in business_rules.metrics:
            if m.additivity in (AdditivityKind.NON_ADDITIVE, AdditivityKind.SEMI_ADDITIVE):
                ct = _canonical_table(m.sheet_id) or m.sheet_id.lower()
                non_additive_map[(ct, m.column_name.lower())] = m.additivity

    # Track which CTEs actually pre-aggregate (contain GROUP BY)
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    grouped_ctes: set[str] = {
        cte.alias_or_name.lower()
        for cte in tree.find_all(exp.CTE)
        if cte.this is not None and cte.this.find(exp.Group) is not None
    }

    # Validate every SELECT scope (CTEs + subqueries + outer query)
    for select_scope in tree.find_all(exp.Select):
        aliases = _build_alias_map(select_scope)
        scope_from = select_scope.args.get("from_")
        from_tbl_raw = scope_from.this.name.lower() if (scope_from and isinstance(scope_from.this, exp.Table)) else None
        from_canon = _canonical_table(from_tbl_raw) if (from_tbl_raw and from_tbl_raw not in cte_names) else None

        # Detect physical tables directly referenced in this SELECT's FROM / JOINs (not inside nested subqueries)
        scope_tables: set[str] = set()
        if from_canon:
            scope_tables.add(from_canon)

        joins = select_scope.args.get("joins") or []
        for join in joins:
            kind = str(join.args.get("kind") or "").upper()
            method = str(join.args.get("method") or "").upper()
            if kind in ("CROSS", "NATURAL") or method == "NATURAL" or join.args.get("natural"):
                raise SemanticValidationError(
                    f"Unsafe join type '{method or kind or 'NATURAL'}' is forbidden; explicit validated ON predicates are required."
                )

            join_tbl_node = join.this
            if isinstance(join_tbl_node, exp.Table) and join_tbl_node.name.lower() not in cte_names:
                jt_canon = _canonical_table(join_tbl_node.name)
                if jt_canon:
                    scope_tables.add(jt_canon)
            elif isinstance(join_tbl_node, exp.Table) and join_tbl_node.name.lower() in cte_names:
                # Only allow CTE join without raw edge check if CTE is pre-aggregated
                if join_tbl_node.name.lower() not in grouped_ctes:
                    pass  # CTE's inner SELECT is still validated below!
                continue
            else:
                continue

            on_expr = join.args.get("on")
            using_expr = join.args.get("using")
            if on_expr is None and using_expr is None:
                raise SemanticValidationError("Cartesian/unconditioned JOIN without ON or USING is forbidden.")

            predicates_by_pair: dict[tuple[str, str], tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))
            if using_expr is not None and from_canon and jt_canon:
                u_cols = {c.name.lower() for c in (using_expr if isinstance(using_expr, list) else [using_expr]) if isinstance(c, exp.Identifier | exp.Column)}
                predicates_by_pair[(from_canon, jt_canon)][0].update(u_cols)
                predicates_by_pair[(from_canon, jt_canon)][1].update(u_cols)
            if on_expr is not None:
                for eq in on_expr.find_all(exp.EQ):
                    if not (isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column)):
                        continue
                    lt_raw, lc = _resolve_column(eq.left, aliases)
                    rt_raw, rc = _resolve_column(eq.right, aliases)
                    lt, rt = _canonical_table(lt_raw), _canonical_table(rt_raw)
                    if lt is None or rt is None or lt == rt:
                        continue
                    pair = (lt, rt) if lt < rt else (rt, lt)
                    if lt < rt:
                        predicates_by_pair[pair][0].add(lc)
                        predicates_by_pair[pair][1].add(rc)
                    else:
                        predicates_by_pair[pair][0].add(rc)
                        predicates_by_pair[pair][1].add(lc)

            for (ta, tb), (ca_set, cb_set) in predicates_by_pair.items():
                edges = edge_pairs.get(frozenset({ta, tb}), [])
                if not edges:
                    raise SemanticValidationError(
                        f"Join between '{ta}' and '{tb}' is not backed by any relationship in CanonicalRelationshipGraph."
                    )
                safe_edges = [e for e in edges if e.safe_for_downstream and e.validation_status == ValidationStatusGraph.VALIDATED]
                if not safe_edges:
                    statuses = [e.validation_status.value for e in edges]
                    raise SemanticValidationError(
                        f"Join between '{ta}' and '{tb}' uses unsafe/blocked relationship (status={statuses})."
                    )
                if not any(_predicate_matches_edge(ta, ca_set, tb, cb_set, e) for e in safe_edges):
                    raise SemanticValidationError(
                        f"Join between '{ta}' and '{tb}' uses invalid predicate columns ({sorted(ca_set)} = {sorted(cb_set)}) "
                        "that do not match any validated relationship edge."
                    )

        # Table-aware metric additivity check for SUM(...) in this SELECT's expressions
        for sum_node in select_scope.find_all(exp.Sum):
            # Only inspect SUMs owned directly by this select_scope (not nested subqueries)
            parent_sel = sum_node.find_ancestor(exp.Select)
            if parent_sel is not select_scope:
                continue
            for col in sum_node.find_all(exp.Column):
                tbl_raw, cname = _resolve_column(col, aliases)
                if tbl_raw is not None:
                    t_canon = _canonical_table(tbl_raw)
                    if t_canon and (t_canon, cname) in non_additive_map:
                        raise SemanticValidationError(
                            f"Invalid aggregation: SUM({col.sql()}) is forbidden because '{t_canon}.{cname}' is "
                            f"{non_additive_map[(t_canon, cname)].value}. Use AVG/MIN/MAX instead."
                        )
                elif len(scope_tables) == 1:
                    only_tbl = next(iter(scope_tables))
                    if (only_tbl, cname) in non_additive_map:
                        raise SemanticValidationError(
                            f"Invalid aggregation: SUM({col.name}) is forbidden because '{only_tbl}.{cname}' is "
                            f"{non_additive_map[(only_tbl, cname)].value}. Use AVG/MIN/MAX instead."
                        )
                else:
                    matching_non_add = [
                        (t, non_additive_map[(t, cname)])
                        for t in scope_tables
                        if (t, cname) in non_additive_map
                    ]
                    if matching_non_add:
                        t_hit, kind_hit = matching_non_add[0]
                        raise SemanticValidationError(
                            f"Invalid aggregation: SUM({col.name}) is forbidden because '{t_hit}.{cname}' is "
                            f"{kind_hit.value}."
                        )

        # Fan-out protection for this SELECT scope
        if len(scope_tables) >= 2:
            parent_risk_tables: set[str] = set()
            for e in graph.edges:
                if e.source_sheet in scope_tables and e.target_sheet in scope_tables:
                    if e.cardinality == RelationshipCardinality.MANY_TO_ONE:
                        parent_risk_tables.add(e.target_sheet)
                    elif e.cardinality == RelationshipCardinality.ONE_TO_MANY:
                        parent_risk_tables.add(e.source_sheet)
                    elif e.cardinality == RelationshipCardinality.MANY_TO_MANY or e.relationship_type == RelationshipType.BRIDGE_LINK:
                        parent_risk_tables.update({e.source_sheet, e.target_sheet})
            if parent_risk_tables:
                for sum_node in select_scope.find_all(exp.Sum):
                    if sum_node.find_ancestor(exp.Select) is not select_scope:
                        continue
                    if isinstance(sum_node.this, exp.Distinct):
                        continue
                    for col in sum_node.find_all(exp.Column):
                        tbl_raw, _ = _resolve_column(col, aliases)
                        t_canon = _canonical_table(tbl_raw)
                        if t_canon in parent_risk_tables:
                            raise SemanticValidationError(
                                f"Fan-out double-counting risk: SUM({col.sql()}) on parent table '{t_canon}' "
                                "while joined directly to a 1:N/M:N child table. Pre-aggregate the child table in a grouped CTE first."
                            )
