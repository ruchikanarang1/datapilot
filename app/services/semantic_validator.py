from typing import Any
import sqlglot
from sqlglot import exp


class SemanticValidationError(Exception):
    """Raised when generated SQL violates the structured QueryIntent."""
    pass


OPERATOR_MAP: dict[type[exp.Expression], str] = {
    exp.EQ: "=",
    exp.NEQ: "!=",
    exp.GT: ">",
    exp.LT: "<",
    exp.GTE: ">=",
    exp.LTE: "<=",
    exp.Like: "LIKE",
    exp.ILike: "LIKE",
}

FLIPPED_OPERATORS: dict[str, str] = {
    "=": "=",
    "!=": "!=",
    ">": "<",
    "<": ">",
    ">=": "<=",
    "<=": ">=",
}

AGG_MAP: dict[str, type[exp.Expression]] = {
    "SUM": exp.Sum,
    "COUNT": exp.Count,
    "AVG": exp.Avg,
    "MIN": exp.Min,
    "MAX": exp.Max,
}


def _normalize_literal(node: exp.Expression) -> str | None:
    """Extracts a clean, unquoted lowercase string from SQL literal nodes."""
    if isinstance(node, exp.Literal):
        return node.name.strip().lower()
    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"
    if isinstance(node, exp.Null):
        return "null"
    # Handle Casts like CAST('2026-10-01' AS DATE) or '2026-10-01'::DATE
    if isinstance(node, exp.Cast):
        return _normalize_literal(node.this)
    return None


def _build_alias_map(tree: exp.Expression) -> dict[str, str]:
    """
    Maps table aliases (and CTE names if unaliased) to physical table names.
    Example: 'FROM orders AS o' -> {'o': 'orders', 'orders': 'orders'}
    """
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    aliases: dict[str, str] = {}

    for table in tree.find_all(exp.Table):
        real_name = table.name.lower()
        if real_name in cte_names:
            continue
        aliases[real_name] = real_name
        if table.alias:
            aliases[table.alias.lower()] = real_name

    return aliases


def _resolve_column(col: exp.Column, aliases: dict[str, str]) -> tuple[str | None, str]:
    """Returns (resolved_table_name, column_name) in lowercase."""
    col_name = col.name.lower()
    table_ref = col.table.lower() if col.table else None
    resolved_table = aliases.get(table_ref, table_ref) if table_ref else None
    return resolved_table, col_name


def _flatten_and(expression: exp.Expression | None) -> list[exp.Expression]:
    """
    Unpacks top-level AND conditions.
    Deliberately keeps OR blocks intact because an OR branch is not a guaranteed filter.
    """
    if expression is None:
        return []
    if isinstance(expression, exp.Paren):
        return _flatten_and(expression.this)
    if isinstance(expression, exp.And):
        return _flatten_and(expression.this) + _flatten_and(expression.expression)
    return [expression]


def _extract_predicates(tree: exp.Expression, aliases: dict[str, str]) -> list[tuple[str | None, str, str, Any]]:
    """
    Extracts guaranteed filter predicates from WHERE clauses and INNER JOIN ON clauses.
    Returns a list of (table, column, operator, normalized_value).
    """
    candidate_expressions: list[exp.Expression] = []

    for where in tree.find_all(exp.Where):
        candidate_expressions.extend(_flatten_and(where.this))

    for join in tree.find_all(exp.Join):
        # Only INNER/CROSS joins act as mandatory row filters; LEFT/RIGHT joins do not.
        side = (join.side or "").upper()
        if side in ("", "INNER") and join.args.get("on"):
            candidate_expressions.extend(_flatten_and(join.args["on"]))

    extracted: list[tuple[str | None, str, str, Any]] = []

    for cond in candidate_expressions:
        # 1. Binary comparison operators (=, !=, >, <, >=, <=, LIKE)
        for op_cls, op_str in OPERATOR_MAP.items():
            if isinstance(cond, op_cls):
                left, right = cond.this, cond.expression

                # Standard: table.col = 'val'
                if isinstance(left, exp.Column) and (val := _normalize_literal(right)) is not None:
                    tbl, col = _resolve_column(left, aliases)
                    extracted.append((tbl, col, op_str, val))

                # Reversed: 'val' = table.col
                elif isinstance(right, exp.Column) and (val := _normalize_literal(left)) is not None and op_str in FLIPPED_OPERATORS:
                    tbl, col = _resolve_column(right, aliases)
                    extracted.append((tbl, col, FLIPPED_OPERATORS[op_str], val))

        # 2. IN operator: table.col IN ('a', 'b')
        if isinstance(cond, exp.In) and isinstance(cond.this, exp.Column):
            tbl, col = _resolve_column(cond.this, aliases)
            values = {
                v for item in cond.expressions
                if (v := _normalize_literal(item)) is not None
            }
            if values:
                extracted.append((tbl, col, "IN", values))
                # If SQL wrote IN ('completed') for a single '=' intent, allow it
                if len(values) == 1:
                    extracted.append((tbl, col, "=", next(iter(values))))

    return extracted


def _validate_filters(
    intent_filters: list[dict[str, Any]],
    actual_predicates: list[tuple[str | None, str, str, Any]],
    aliases: dict[str, str],
) -> list[str]:
    """Checks that every required QueryFilter is present in the SQL AST."""
    errors: list[str] = []
    unique_physical_tables = set(aliases.values())

    for req in intent_filters:
        req_table = req["table"].strip().lower()
        req_col = req["column"].strip().lower()
        req_op = req["operator"].strip().upper()
        req_val_raw = str(req["value"]).strip().lower()

        if req_op == "IN":
            req_val: Any = {v.strip() for v in req_val_raw.split(",") if v.strip()}
        else:
            req_val = req_val_raw

        matched = False
        for act_table, act_col, act_op, act_val in actual_predicates:
            if act_col != req_col or act_op != req_op:
                continue

            # Match table explicitly, or implicitly if query only touches 1 table
            table_matches = (
                act_table == req_table
                or (act_table is None and len(unique_physical_tables) == 1 and req_table in unique_physical_tables)
            )
            if not table_matches:
                continue

            if req_op == "IN" and isinstance(act_val, set):
                if req_val.issubset(act_val):
                    matched = True
                    break
            elif act_val == req_val:
                matched = True
                break

        if not matched:
            errors.append(
                f"Missing or mismatched required filter: {req_table}.{req_col} {req_op} '{req['value']}'"
            )

    return errors


def _validate_group_by(
    tree: exp.Expression,
    intent_group_by: list[str],
    aliases: dict[str, str],
) -> list[str]:
    """Ensures every requested grouping dimension appears in a GROUP BY clause."""
    if not intent_group_by:
        return []

    errors: list[str] = []
    actual_groups: set[tuple[str | None, str]] = set()

    for group in tree.find_all(exp.Group):
        for expr in group.expressions:
            if isinstance(expr, exp.Column):
                actual_groups.add(_resolve_column(expr, aliases))

    for req_dim in intent_group_by:
        parts = req_dim.strip().lower().split(".")
        req_table = parts[0] if len(parts) == 2 else None
        req_col = parts[-1]

        found = any(
            act_col == req_col and (req_table is None or act_table in (req_table, None))
            for act_table, act_col in actual_groups
        )
        if not found:
            errors.append(f"Missing required GROUP BY dimension: {req_dim}")

    return errors


def _validate_aggregation(tree: exp.Expression, aggregation: str | None) -> list[str]:
    """Ensures the requested aggregation function is used in the query."""
    if not aggregation:
        return []

    agg_upper = aggregation.strip().upper()
    agg_cls = AGG_MAP.get(agg_upper)
    if agg_cls and not list(tree.find_all(agg_cls)):
        return [f"Missing required aggregation function: {agg_upper}(...)"]
    return []


def _validate_sort_and_limit(
    tree: exp.Expression,
    sort_direction: str | None,
    limit: int | None,
) -> list[str]:
    """Ensures top-N / ranking queries enforce sort direction and LIMIT."""
    errors: list[str] = []

    if sort_direction:
        req_dir = sort_direction.strip().upper()
        orders = list(tree.find_all(exp.Ordered))
        if not orders:
            errors.append(f"Missing required ORDER BY ({req_dir}) clause.")
        else:
            has_matching_dir = any(
                ("DESC" if o.args.get("desc") else "ASC") == req_dir
                for o in orders
            )
            if not has_matching_dir:
                errors.append(f"Incorrect sort direction: expected {req_dir}.")

    if limit is not None:
        limit_node = tree.find(exp.Limit)
        if not limit_node or not isinstance(limit_node.expression, exp.Literal):
            errors.append(f"Missing required LIMIT {limit} clause.")
        elif int(limit_node.expression.name) != limit:
            errors.append(
                f"Incorrect LIMIT value: expected {limit}, got {limit_node.expression.name}."
            )

    return errors


def validate_sql_semantics(query: str, intent: dict[str, Any] | None) -> None:
    """
    Production semantic validator.
    Parses the PostgreSQL AST and verifies filters, grouping, aggregations,
    sort direction, and limits against QueryIntent.
    """
    if not intent:
        return

    try:
        tree = sqlglot.parse_one(query, read="postgres")
    except sqlglot.errors.ParseError as exc:
        raise SemanticValidationError(f"SQL syntax could not be parsed for semantic check: {exc}") from exc

    aliases = _build_alias_map(tree)
    predicates = _extract_predicates(tree, aliases)

    violations: list[str] = []
    violations.extend(_validate_filters(intent.get("filters", []), predicates, aliases))
    violations.extend(_validate_group_by(tree, intent.get("group_by", []), aliases))
    violations.extend(_validate_aggregation(tree, intent.get("aggregation")))
    violations.extend(
        _validate_sort_and_limit(
            tree,
            intent.get("sort_direction"),
            intent.get("limit"),
        )
    )

    if violations:
        formatted = "\n- ".join(violations)
        raise SemanticValidationError(
            f"Generated SQL failed semantic verification against user intent:\n- {formatted}"
        )