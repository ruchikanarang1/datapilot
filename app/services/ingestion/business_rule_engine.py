from __future__ import annotations

import re
from datetime import date, datetime
from hashlib import sha256
from typing import Any, Sequence

from app.schemas.canonical_table import TabularSource

from app.schemas.business_rules import (
    AdditivityKind,
    BatchBusinessRulesAndMetrics,
    DiscoveredBusinessRule,
    RuleCategory,
    UnifiedMetricSpec,
)
from app.schemas.cleaning_plan import BatchEvidenceProfile
from app.schemas.semantic_understanding import (
    BatchSemanticUnderstanding,
    BusinessRole,
    TableKind,
)
from app.services.ingestion.cleaner import sanitize_identifier
from app.services.ingestion.evidence_profiler import _normalize_raw_token
from app.services.ingestion.operator_registry import _coerce_numeric_or_financial
from app.services.ingestion.operators.financial_and_temporal import (
    parse_discount,
    parse_period_or_date,
)


def _rule_id(sheet_id: str, cat: str, expr: str) -> str:
    return f"rule_{sha256(f'{sheet_id}:{cat}:{expr}'.encode('utf-8')).hexdigest()[:12]}"


_UNIT_NUM_RE = re.compile(r"^\s*([-+]?[\d,]+(?:\.\d+)?)\s*(?:/\s*)?[A-Za-z%]+.*$")


def _to_numeric_vector(raw_vals: list[Any], is_ratio: bool) -> list[float | None]:
    out: list[float | None] = []
    for v in raw_vals:
        if v is None:
            out.append(None)
            continue
        if is_ratio:
            val, _, _ = parse_discount(v)
            out.append(val)
        else:
            val, _, _ = _coerce_numeric_or_financial(v)
            if val is None and isinstance(v, str):
                m = _UNIT_NUM_RE.match(v)
                if m:
                    try:
                        val = float(m.group(1).replace(",", ""))
                    except ValueError:
                        val = None
            out.append(val)
    return out


def _close(a: float, b: float, rel_tol: float = 0.005, abs_tol: float = 0.02) -> bool:
    return abs(a - b) <= max(abs_tol, rel_tol * max(abs(a), abs(b), 1.0))


def _discover_arithmetic_rules(
    sheet: TabularSource,
    col_idx: dict[str, int],
    measure_cols: list[str],
    ratio_cols: set[str],
) -> tuple[list[DiscoveredBusinessRule], set[str]]:
    """Discover C ≈ A * B, C ≈ A * (1 - R), and C ≈ A - B invariants from actual row values."""
    if len(measure_cols) < 2 or len(sheet.rows) < 3:
        return [], set()

    vecs: dict[str, list[float | None]] = {}
    for cname in measure_cols[:8]:
        idx = col_idx[cname]
        raw_vals = [_normalize_raw_token(r[idx] if idx < len(r) else None) for r in sheet.rows]
        vecs[cname] = _to_numeric_vector(raw_vals, is_ratio=(cname in ratio_cols))

    rules: list[DiscoveredBusinessRule] = []
    unit_rate_factors: set[str] = set()
    pure_measures = [c for c in measure_cols[:8] if c not in ratio_cols]

    # 1. Multiplicative invariant: C ≈ A * B (e.g. gross ≈ qty * unit_price)
    for i in range(len(pure_measures)):
        for j in range(i + 1, len(pure_measures)):
            a_col, b_col = pure_measures[i], pure_measures[j]
            va, vb = vecs[a_col], vecs[b_col]
            for c_col in pure_measures:
                if c_col in (a_col, b_col):
                    continue
                vc = vecs[c_col]
                eval_cnt, match_cnt, miss_cnt = 0, 0, 0
                viol_idx: list[int] = []
                for r_i, (xa, xb, xc) in enumerate(zip(va, vb, vc)):
                    if xa is None or xb is None or xc is None:
                        miss_cnt += 1
                        continue
                    if xa == 0 and xb == 0 and xc == 0:
                        continue
                    eval_cnt += 1
                    if _close(xc, xa * xb):
                        match_cnt += 1
                    else:
                        if len(viol_idx) < 20:
                            viol_idx.append(r_i)
                if eval_cnt >= 3 and (match_cnt / eval_cnt) >= 0.65:
                    ratio = round(match_cnt / eval_cnt, 4)
                    expr = f"{c_col} ≈ {a_col} * {b_col}"
                    rules.append(
                        DiscoveredBusinessRule(
                            rule_id=_rule_id(sheet.sheet_id, "mul", expr),
                            sheet_id=sheet.sheet_id,
                            sheet_name=sheet.sheet_name,
                            rule_category=RuleCategory.ARITHMETIC_INVARIANT,
                            expression=expr,
                            involved_columns=[c_col, a_col, b_col],
                            rows_evaluated=eval_cnt,
                            rows_matched=match_cnt,
                            rows_violated=eval_cnt - match_cnt,
                            rows_missing_input=miss_cnt,
                            match_ratio=ratio,
                            tolerance=0.02,
                            violation_row_indices=viol_idx,
                            confidence=round(min(0.98, 0.5 + 0.48 * ratio), 4),
                            validation_status="verified" if ratio >= 0.95 else "partial_mismatch",
                        )
                    )
                    # Identify non-additive rate/price factor: if one factor has decimals & the other is integer counts
                    a_ints = all(float(x).is_integer() for x in va if x is not None)
                    b_ints = all(float(x).is_integer() for x in vb if x is not None)
                    if a_ints and not b_ints:
                        unit_rate_factors.add(b_col)
                    elif b_ints and not a_ints:
                        unit_rate_factors.add(a_col)

    # 2. Discounted net invariant: C ≈ A * (1 - R)
    for r_col in ratio_cols:
        if r_col not in vecs:
            continue
        vr = vecs[r_col]
        for a_col in pure_measures:
            for c_col in pure_measures:
                if a_col == c_col:
                    continue
                va, vc = vecs[a_col], vecs[c_col]
                eval_cnt, match_cnt, miss_cnt = 0, 0, 0
                viol_idx = []
                for r_i, (xa, xr, xc) in enumerate(zip(va, vr, vc)):
                    if xa is None or xc is None:
                        miss_cnt += 1
                        continue
                    eff_r = 0.0 if xr is None else xr
                    if not (0.0 <= eff_r <= 1.0):
                        continue
                    eval_cnt += 1
                    if _close(xc, xa * (1.0 - eff_r)):
                        match_cnt += 1
                    elif len(viol_idx) < 20:
                        viol_idx.append(r_i)
                if eval_cnt >= 3 and (match_cnt / eval_cnt) >= 0.65:
                    # Avoid trivial match when all discounts are 0 and A == C
                    non_zero_r = any(x is not None and x > 0 for x in vr)
                    if not non_zero_r:
                        continue
                    ratio = round(match_cnt / eval_cnt, 4)
                    expr = f"{c_col} ≈ {a_col} * (1 - {r_col})"
                    rules.append(
                        DiscoveredBusinessRule(
                            rule_id=_rule_id(sheet.sheet_id, "disc", expr),
                            sheet_id=sheet.sheet_id,
                            sheet_name=sheet.sheet_name,
                            rule_category=RuleCategory.ARITHMETIC_INVARIANT,
                            expression=expr,
                            involved_columns=[c_col, a_col, r_col],
                            rows_evaluated=eval_cnt,
                            rows_matched=match_cnt,
                            rows_violated=eval_cnt - match_cnt,
                            rows_missing_input=miss_cnt,
                            match_ratio=ratio,
                            tolerance=0.02,
                            violation_row_indices=viol_idx,
                            confidence=round(min(0.98, 0.5 + 0.48 * ratio), 4),
                            validation_status="verified" if ratio >= 0.95 else "partial_mismatch",
                        )
                    )

    # 3. Additive difference invariant: C ≈ A - B (e.g. profit ≈ revenue - cost)
    for a_col in pure_measures:
        for b_col in pure_measures:
            if a_col == b_col:
                continue
            va, vb = vecs[a_col], vecs[b_col]
            for c_col in pure_measures:
                if c_col in (a_col, b_col):
                    continue
                vc = vecs[c_col]
                eval_cnt, match_cnt, miss_cnt = 0, 0, 0
                viol_idx = []
                for r_i, (xa, xb, xc) in enumerate(zip(va, vb, vc)):
                    if xa is None or xb is None or xc is None:
                        miss_cnt += 1
                        continue
                    if xb == 0:
                        continue
                    eval_cnt += 1
                    if _close(xc, xa - xb):
                        match_cnt += 1
                    elif len(viol_idx) < 20:
                        viol_idx.append(r_i)
                if eval_cnt >= 3 and (match_cnt / eval_cnt) >= 0.70:
                    ratio = round(match_cnt / eval_cnt, 4)
                    expr = f"{c_col} ≈ {a_col} - {b_col}"
                    rules.append(
                        DiscoveredBusinessRule(
                            rule_id=_rule_id(sheet.sheet_id, "sub", expr),
                            sheet_id=sheet.sheet_id,
                            sheet_name=sheet.sheet_name,
                            rule_category=RuleCategory.ARITHMETIC_INVARIANT,
                            expression=expr,
                            involved_columns=[c_col, a_col, b_col],
                            rows_evaluated=eval_cnt,
                            rows_matched=match_cnt,
                            rows_violated=eval_cnt - match_cnt,
                            rows_missing_input=miss_cnt,
                            match_ratio=ratio,
                            tolerance=0.02,
                            violation_row_indices=viol_idx,
                            confidence=round(min(0.98, 0.5 + 0.48 * ratio), 4),
                            validation_status="verified" if ratio >= 0.95 else "partial_mismatch",
                        )
                    )

    return rules, unit_rate_factors


def _discover_temporal_rules(
    sheet: TabularSource,
    col_idx: dict[str, int],
    ts_cols: list[str],
) -> list[DiscoveredBusinessRule]:
    """Discover temporal ordering invariants (e.g. ship_dt >= order_dt) across timestamp columns."""
    if len(ts_cols) < 2 or len(sheet.rows) < 3:
        return []
    parsed_dates: dict[str, list[date | None]] = {}
    for tc in ts_cols[:5]:
        idx = col_idx[tc]
        vals: list[date | None] = []
        for r in sheet.rows:
            rv = _normalize_raw_token(r[idx] if idx < len(r) else None)
            if rv is None:
                vals.append(None)
            elif isinstance(rv, datetime):
                vals.append(rv.date())
            elif isinstance(rv, date):
                vals.append(rv)
            else:
                dt, _, _, _ = parse_period_or_date(rv)
                vals.append(dt)
        parsed_dates[tc] = vals

    rules: list[DiscoveredBusinessRule] = []
    for i in range(len(ts_cols[:5])):
        for j in range(i + 1, len(ts_cols[:5])):
            ca, cb = ts_cols[i], ts_cols[j]
            da, db = parsed_dates[ca], parsed_dates[cb]
            pairs = [(idx, a, b) for idx, (a, b) in enumerate(zip(da, db)) if a is not None and b is not None]
            if len(pairs) < 3:
                continue
            ge_viol = [idx for idx, a, b in pairs if b < a]
            le_viol = [idx for idx, a, b in pairs if a < b]
            # Pick the dominant ordering direction
            if len(ge_viol) <= len(le_viol):
                earlier, later, viols = ca, cb, ge_viol
            else:
                earlier, later, viols = cb, ca, le_viol
            matched = len(pairs) - len(viols)
            ratio = round(matched / len(pairs), 4)
            if ratio >= 0.75 and len(pairs) > 0:
                expr = f"{later} >= {earlier}"
                rules.append(
                    DiscoveredBusinessRule(
                        rule_id=_rule_id(sheet.sheet_id, "temp", expr),
                        sheet_id=sheet.sheet_id,
                        sheet_name=sheet.sheet_name,
                        rule_category=RuleCategory.TEMPORAL_ORDERING,
                        expression=expr,
                        involved_columns=[later, earlier],
                        rows_evaluated=len(pairs),
                        rows_matched=matched,
                        rows_violated=len(viols),
                        rows_missing_input=len(sheet.rows) - len(pairs),
                        match_ratio=ratio,
                        violation_row_indices=viols[:20],
                        confidence=round(min(0.97, 0.5 + 0.47 * ratio), 4),
                        validation_status="verified" if ratio == 1.0 else "partial_mismatch",
                    )
                )
    return rules


def _discover_sign_constraints(
    sheet: TabularSource,
    col_idx: dict[str, int],
    measure_cols: list[str],
    ratio_cols: set[str],
) -> list[DiscoveredBusinessRule]:
    """Detect rare negative sign violations in predominantly non-negative measure columns."""
    rules: list[DiscoveredBusinessRule] = []
    for cname in measure_cols:
        if cname in ratio_cols:
            continue
        idx = col_idx[cname]
        raw_vals = [_normalize_raw_token(r[idx] if idx < len(r) else None) for r in sheet.rows]
        nums = _to_numeric_vector(raw_vals, is_ratio=False)
        non_null = [(i, n) for i, n in enumerate(nums) if n is not None]
        if len(non_null) < 4:
            continue
        neg_indices = [i for i, n in non_null if n < 0]
        if 0 < len(neg_indices) <= max(1, int(0.25 * len(non_null))):
            matched = len(non_null) - len(neg_indices)
            ratio = round(matched / len(non_null), 4)
            expr = f"{cname} >= 0"
            rules.append(
                DiscoveredBusinessRule(
                    rule_id=_rule_id(sheet.sheet_id, "sign", expr),
                    sheet_id=sheet.sheet_id,
                    sheet_name=sheet.sheet_name,
                    rule_category=RuleCategory.SIGN_CONSTRAINT,
                    expression=expr,
                    involved_columns=[cname],
                    rows_evaluated=len(non_null),
                    rows_matched=matched,
                    rows_violated=len(neg_indices),
                    rows_missing_input=len(sheet.rows) - len(non_null),
                    match_ratio=ratio,
                    violation_row_indices=neg_indices[:20],
                    confidence=round(min(0.95, 0.55 + 0.40 * ratio), 4),
                    validation_status="partial_mismatch",
                )
            )
    return rules


def discover_business_rules_and_metrics(
    sheets: Sequence[TabularSource],
    evidence: BatchEvidenceProfile,
    semantic: BatchSemanticUnderstanding,
) -> BatchBusinessRulesAndMetrics:
    """Phase 2.3: Discover cross-column invariants and build evidence-backed UnifiedMetricSpecs."""
    t_sem_map = {t.sheet_id: t for t in semantic.tables}
    all_rules: list[DiscoveredBusinessRule] = []
    metrics: list[UnifiedMetricSpec] = []
    warnings: list[str] = []

    for sheet in sheets:
        t_sem = t_sem_map.get(sheet.sheet_id)
        if t_sem is None:
            continue
        seen_names: set[str] = set()
        clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]
        col_idx = {n: i for i, n in enumerate(clean_names)}

        measure_cols = [
            c.column_name
            for c in t_sem.columns
            if c.business_role in (BusinessRole.MEASURE, BusinessRole.DERIVED_METRIC)
            and c.column_name in col_idx
        ]
        ratio_cols = {
            c.column_name
            for c in t_sem.columns
            if c.business_role == BusinessRole.DERIVED_METRIC or c.unit == "%"
        }
        ts_cols = [
            c.column_name
            for c in t_sem.columns
            if c.business_role == BusinessRole.TIMESTAMP and c.column_name in col_idx
        ]

        arith_rules, unit_rate_factors = _discover_arithmetic_rules(sheet, col_idx, measure_cols, ratio_cols)
        temp_rules = _discover_temporal_rules(sheet, col_idx, ts_cols)
        sign_rules = _discover_sign_constraints(sheet, col_idx, measure_cols, ratio_cols)
        sheet_rules = [*arith_rules, *temp_rules, *sign_rules]
        all_rules.extend(sheet_rules)

        for r in sheet_rules:
            if r.validation_status == "partial_mismatch":
                warnings.append(
                    f"[{sheet.sheet_name}] Rule '{r.expression}' matched {r.rows_matched}/{r.rows_evaluated} rows "
                    f"({r.rows_violated} violation(s) at rows {r.violation_row_indices[:5]})."
                )

        partial_mismatch_cols = {
            col
            for r in sheet_rules
            if r.validation_status == "partial_mismatch" and r.match_ratio < 0.90
            for col in r.involved_columns
        }

        # Build UnifiedMetricSpec per measure/derived metric
        for c_sem in t_sem.columns:
            if c_sem.business_role not in (BusinessRole.MEASURE, BusinessRole.DERIVED_METRIC):
                continue
            cname = c_sem.column_name
            ev_notes: list[str] = [f"table_kind={t_sem.table_kind.value}", f"semantic_type={c_sem.semantic_type}"]
            is_uncertain = c_sem.inference.unresolved or not c_sem.inference.safe_for_downstream
            reason = c_sem.inference.abstention_reason

            if cname in partial_mismatch_cols:
                is_uncertain = True
                reason = reason or "Partial arithmetic invariant mismatch requires reconciliation."
                ev_notes.append("partial_arithmetic_mismatch")

            if c_sem.business_role == BusinessRole.DERIVED_METRIC or c_sem.unit == "%":
                additivity = AdditivityKind.NON_ADDITIVE
                aggs = ["AVG", "MIN", "MAX"]
                formula = f"AVG({cname})"
                ev_notes.append("ratio_or_percentage_non_additive")
            elif cname in unit_rate_factors:
                additivity = AdditivityKind.NON_ADDITIVE
                aggs = ["AVG", "MIN", "MAX"]
                formula = f"AVG({cname})"
                ev_notes.append("discovered_as_unit_rate_factor_in_multiplication_invariant")
            elif t_sem.table_kind == TableKind.SNAPSHOT:
                additivity = AdditivityKind.SEMI_ADDITIVE
                aggs = ["AVG", "MIN", "MAX"]
                formula = f"AVG({cname})"
                ev_notes.append("snapshot_table_semi_additive_across_time")
            elif t_sem.table_kind in (TableKind.TRANSACTIONAL, TableKind.AGGREGATE):
                lower_c = cname.lower()
                if lower_c.startswith(("date_", "dt_")) or lower_c in ("date_val", "timestamp"):
                    continue
                if any(tok in lower_c for tok in ("rate", "unit_price", "price_per")):
                    additivity = AdditivityKind.NON_ADDITIVE
                    aggs = ["AVG", "MIN", "MAX", "COUNT"]
                    formula = f"AVG({cname})"
                    ev_notes.append("rate_or_unit_price_non_additive")
                elif lower_c.startswith(("opening", "closing")):
                    additivity = AdditivityKind.SEMI_ADDITIVE
                    aggs = ["AVG", "MIN", "MAX", "COUNT"]
                    formula = f"AVG({cname})"
                    ev_notes.append("opening_or_closing_balance_semi_additive")
                else:
                    additivity = AdditivityKind.ADDITIVE
                    aggs = ["SUM", "AVG", "MIN", "MAX", "COUNT"]
                    formula = f"SUM({cname})"
                    ev_notes.append("additive_measure_in_transactional_or_aggregate_table")
            elif t_sem.table_kind == TableKind.MASTER_REFERENCE:
                additivity = AdditivityKind.NON_ADDITIVE
                aggs = ["AVG", "MIN", "MAX", "COUNT"]
                formula = f"AVG({cname})"
                is_uncertain = True
                reason = reason or f"Master-reference measure '{cname}' defaults to non-additive until confirmed."
                ev_notes.append("master_reference_attribute_measure_default_non_additive")
            else:
                additivity = AdditivityKind.NON_ADDITIVE
                aggs = ["AVG", "MIN", "MAX", "COUNT"]
                formula = f"AVG({cname})"
                is_uncertain = True
                reason = reason or f"Uncertain additivity for '{cname}' in '{t_sem.table_kind.value}' table."

            metrics.append(
                UnifiedMetricSpec(
                    sheet_id=sheet.sheet_id,
                    column_name=cname,
                    semantic_name=c_sem.semantic_name,
                    additivity=additivity,
                    valid_aggregations=aggs,
                    default_formula=formula,
                    unit=c_sem.unit,
                    currency=c_sem.currency,
                    is_uncertain=is_uncertain,
                    uncertainty_reason=reason,
                    evidence=ev_notes,
                )
            )

    return BatchBusinessRulesAndMetrics(
        discovered_rules=all_rules,
        metrics=metrics,
        warnings=warnings,
    )
