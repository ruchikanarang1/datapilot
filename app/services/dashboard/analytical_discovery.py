from __future__ import annotations

import re
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.schemas.dashboard import SemanticModel

logger = structlog.get_logger(__name__)

_DATE_COL_RE = re.compile(r"(date|time|created|updated|month|year|day)", re.IGNORECASE)


def _qualify(table_name: str, target_schema: str, dialect_name: str) -> str:
    if dialect_name != "sqlite" and target_schema not in ("public", "main"):
        return f"{target_schema}.{table_name}"
    return table_name


async def run_analytical_discovery(
    engine: AsyncEngine,
    target_schema: str,
    schema: dict[str, Any],
    semantic_model: SemanticModel,
) -> str:
    """Run targeted deterministic SQL queries to discover distributions, temporal coverage, and cardinality."""
    dialect_name = engine.dialect.name
    findings: list[str] = ["=== ANALYTICAL DISCOVERY (PRE-PLANNING) ==="]

    async with engine.connect() as conn:
        for table_name, info in list(schema.items())[:6]:
            qual = _qualify(table_name, target_schema, dialect_name)
            try:
                cnt_row = (await conn.execute(text(f"SELECT COUNT(*) FROM {qual}"))).scalar()
                row_count = int(cnt_row or 0)
            except Exception:
                row_count = 0

            findings.append(f"\nTable `{table_name}`: {row_count} total rows")
            if row_count == 0:
                findings.append("  - [EMPTY TABLE] Do not build charts on this table.")
                continue

            cols = info.get("columns", [])
            # 1. Temporal coverage check (first date-like column)
            date_cols = [
                c["name"]
                for c in cols
                if "DATE" in str(c.get("type", "")).upper()
                or "TIME" in str(c.get("type", "")).upper()
                or _DATE_COL_RE.search(c["name"])
            ]
            for dcol in date_cols[:1]:
                try:
                    res = (
                        await conn.execute(
                            text(
                                f"SELECT MIN({dcol}), MAX({dcol}), COUNT(DISTINCT {dcol}) FROM {qual} WHERE {dcol} IS NOT NULL"
                            )
                        )
                    ).first()
                    if res:
                        findings.append(
                            f"  - Temporal `{dcol}`: min={res[0]}, max={res[1]}, distinct_periods={res[2]}"
                        )
                        if (res[2] or 0) <= 1:
                            findings.append(
                                f"    [RULE] Only {res[2]} reporting period(s) — DO NOT create a time-series growth/trend chart on `{dcol}`."
                            )
                except Exception:
                    pass

            # 2. Top 3 numeric measures stats
            tbl_metrics = [m for m in semantic_model.metrics if m.source_table == table_name][:3]
            for m in tbl_metrics:
                col = m.source_columns[0]
                try:
                    res = (
                        await conn.execute(
                            text(
                                f"SELECT MIN({col}), AVG({col}), MAX({col}) FROM {qual} WHERE {col} IS NOT NULL"
                            )
                        )
                    ).first()
                    if res and res[0] is not None:
                        findings.append(
                            f"  - Measure `{col}` ({m.additivity.value}, valid_aggs={m.valid_aggregations}): "
                            f"min={res[0]}, avg={round(float(res[1]), 2)}, max={res[2]}"
                        )
                except Exception:
                    pass

            # 3. Top 3 categorical dimensions cardinality
            dim_cols = [
                d.split(".", 1)[1]
                for d in semantic_model.dimensions
                if d.startswith(f"{table_name}.") and d.split(".", 1)[1] not in date_cols
            ][:3]
            for dcol in dim_cols:
                try:
                    distinct_cnt = (
                        await conn.execute(
                            text(f"SELECT COUNT(DISTINCT {dcol}) FROM {qual} WHERE {dcol} IS NOT NULL")
                        )
                    ).scalar()
                    findings.append(f"  - Dimension `{dcol}`: distinct_values={distinct_cnt}")
                    if (distinct_cnt or 0) > 12:
                        findings.append(
                            f"    [RULE] High cardinality ({distinct_cnt}) — use Top-N `bar` (LIMIT 10), NEVER `pie`/`donut`."
                        )
                except Exception:
                    pass

    return "\n".join(findings)
