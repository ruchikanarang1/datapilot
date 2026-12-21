from __future__ import annotations

import re
from typing import Any

from app.schemas.dashboard import MeasureAdditivity, MetricDefinition, SemanticModel

_NON_ADDITIVE_RE = re.compile(
    r"(price|rate|ratio|margin|pct|percent|discount|score|avg|average|unit_)",
    re.IGNORECASE,
)
_SEMI_ADDITIVE_RE = re.compile(
    r"(balance|stock|inventory|headcount|on_hand)",
    re.IGNORECASE,
)
_ADDITIVE_RE = re.compile(
    r"(revenue|sales|amount|total|qty|quantity|cost|profit|spend|budget|count|units)",
    re.IGNORECASE,
)
_CURRENCY_RE = re.compile(r"(revenue|sales|amount|price|cost|profit|spend|budget|salary)", re.IGNORECASE)
_PERCENT_RE = re.compile(r"(pct|percent|margin|rate|ratio|discount)", re.IGNORECASE)
_ID_RE = re.compile(r"(^id$|_id$|_key$|_code$|_sku$)", re.IGNORECASE)
_NUMERIC_TYPES = ("INT", "BIGINT", "SMALLINT", "NUMERIC", "DECIMAL", "FLOAT", "REAL", "DOUBLE")


def build_semantic_model(
    schema: dict[str, Any],
    *,
    precomputed_metrics: list[Any] | None = None,
) -> SemanticModel:
    """Deterministically build a SemanticModel & MetricDefinition registry from inspected schema + Phase 2.3 evidence."""
    entities: list[str] = []
    dimensions: list[str] = []
    measures: list[str] = []
    identifiers: list[str] = []
    table_grains: dict[str, str] = {}
    metrics: list[MetricDefinition] = []
    pre_by_col = {
        getattr(m, "column_name", None): m
        for m in (precomputed_metrics or [])
        if getattr(m, "column_name", None)
    }

    for table_name, info in schema.items():
        entities.append(table_name)
        pks = info.get("primary_keys") or []
        table_grains[table_name] = f"1 row per ({', '.join(pks)})" if pks else "event / record grain"

        for col in info.get("columns", []):
            col_name = col["name"]
            col_type = str(col.get("type", "")).upper()
            fq = f"{table_name}.{col_name}"

            if _ID_RE.search(col_name) or col_name in pks:
                identifiers.append(fq)
                continue

            is_num = any(t in col_type for t in _NUMERIC_TYPES)
            if not is_num:
                dimensions.append(fq)
                continue

            measures.append(fq)
            pre = pre_by_col.get(col_name)
            if pre is not None:
                add_val = getattr(pre.additivity, "value", str(pre.additivity))
                additivity = MeasureAdditivity(add_val)
                valid_aggs = list(pre.valid_aggregations)
                agg_fn = valid_aggs[0] if valid_aggs else "AVG"
                formula = f"{agg_fn}({fq})"
                unit = pre.unit or pre.currency or ""
                currency_sym = "$" if unit == "USD" else (unit if pre.currency else "")
                uncertain = bool(pre.is_uncertain)
                reason = pre.uncertainty_reason
            else:
                unit = "USD" if _CURRENCY_RE.search(col_name) else ("%" if _PERCENT_RE.search(col_name) else "")
                currency_sym = "$" if unit == "USD" else ""

                if _NON_ADDITIVE_RE.search(col_name):
                    additivity = MeasureAdditivity.NON_ADDITIVE
                    valid_aggs = ["AVG", "MIN", "MAX"]
                    formula = f"AVG({fq})"
                    uncertain = False
                    reason = None
                elif _SEMI_ADDITIVE_RE.search(col_name):
                    additivity = MeasureAdditivity.SEMI_ADDITIVE
                    valid_aggs = ["AVG", "MIN", "MAX"]
                    formula = f"AVG({fq})"
                    uncertain = False
                    reason = None
                elif _ADDITIVE_RE.search(col_name):
                    additivity = MeasureAdditivity.ADDITIVE
                    valid_aggs = ["SUM", "AVG", "MIN", "MAX", "COUNT"]
                    formula = f"SUM({fq})"
                    uncertain = False
                    reason = None
                else:
                    additivity = MeasureAdditivity.NON_ADDITIVE
                    valid_aggs = ["AVG", "MIN", "MAX", "COUNT"]
                    formula = f"AVG({fq})"
                    uncertain = True
                    reason = f"Ambiguous numeric column '{col_name}'; defaulting to non-additive (AVG) instead of SUM."

            metrics.append(
                MetricDefinition(
                    metric_id=f"{table_name}_{col_name}",
                    name=col_name.replace("_", " ").title(),
                    formula=formula,
                    source_table=table_name,
                    source_columns=[col_name],
                    additivity=additivity,
                    valid_aggregations=valid_aggs,
                    unit=unit,
                    currency_symbol=currency_sym,
                    is_uncertain=uncertain,
                    uncertainty_reason=reason,
                )
            )

    return SemanticModel(
        entities=entities,
        dimensions=dimensions,
        measures=measures,
        identifiers=identifiers,
        table_grains=table_grains,
        metrics=metrics,
    )
