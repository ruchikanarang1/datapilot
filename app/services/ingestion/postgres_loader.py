from __future__ import annotations

import re
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.engine import analytics_engine
from app.schemas.ingestion import TableLoadSummary, TargetTableSpec
from app.services.ingestion.normalizer import PreparedTable

logger = structlog.get_logger(__name__)

_SAFE_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _validate_ident(name: str) -> str:
    if not _SAFE_IDENT_RE.match(name):
        raise ValueError(f"Unsafe SQL identifier: '{name}'")
    return name


def _build_create_table_sql(
    schema_name: str,
    spec: TargetTableSpec,
    *,
    dialect_name: str,
) -> tuple[str, list[str]]:
    """Build CREATE TABLE and CREATE INDEX DDL statements."""
    _validate_ident(schema_name)
    table_name = _validate_ident(spec.table_name)
    qualified = f"{schema_name}.{table_name}" if dialect_name != "sqlite" else table_name

    col_defs: list[str] = []
    if spec.use_surrogate_key:
        if dialect_name == "postgresql":
            col_defs.append("id BIGSERIAL PRIMARY KEY")
        else:
            col_defs.append("id INTEGER PRIMARY KEY AUTOINCREMENT")

    for col in spec.columns:
        if spec.use_surrogate_key and col.name == "id":
            continue
        col_name = _validate_ident(col.name)
        null_sql = "" if col.nullable else " NOT NULL"
        col_defs.append(f"{col_name} {col.sql_type}{null_sql}")

    if not spec.use_surrogate_key and spec.primary_key:
        pk_cols = ", ".join(_validate_ident(c) for c in spec.primary_key)
        col_defs.append(f"PRIMARY KEY ({pk_cols})")

    for fk in spec.foreign_keys:
        fk_col = _validate_ident(fk.column)
        ref_tbl = _validate_ident(fk.references_table)
        ref_col = _validate_ident(fk.references_column)
        ref_qualified = f"{schema_name}.{ref_tbl}" if dialect_name != "sqlite" else ref_tbl
        col_defs.append(
            f"FOREIGN KEY ({fk_col}) REFERENCES {ref_qualified} ({ref_col})"
        )

    ddl = f"CREATE TABLE IF NOT EXISTS {qualified} (\n  " + ",\n  ".join(col_defs) + "\n)"

    index_ddls: list[str] = []
    valid_cols = {c.name for c in spec.columns}
    for idx_col in spec.indexes:
        # Guard against LLM emitting full SQL or invalid column names in indexes
        candidate = idx_col.strip()
        if not _SAFE_IDENT_RE.match(candidate) or candidate not in valid_cols:
            logger.warning("skipped_invalid_index_spec", table=table_name, index_spec=idx_col)
            continue
        safe_col = _validate_ident(candidate)
        idx_name = _validate_ident(f"idx_{table_name}_{safe_col}"[:60])
        index_ddls.append(
            f"CREATE INDEX IF NOT EXISTS {idx_name} ON {qualified} ({safe_col})"
        )

    return ddl, index_ddls


async def _bulk_insert_rows(
    conn,
    *,
    schema_name: str,
    table_name: str,
    columns: list[str],
    records: list[tuple[Any, ...]],
    dialect_name: str,
) -> None:
    if not records:
        return

    if dialect_name == "postgresql":
        # High-speed asyncpg COPY protocol
        raw_conn = await conn.get_raw_connection()
        asyncpg_conn = getattr(raw_conn, "driver_connection", None) or raw_conn
        if hasattr(asyncpg_conn, "copy_records_to_table"):
            await asyncpg_conn.copy_records_to_table(
                table_name,
                schema_name=schema_name,
                columns=columns,
                records=records,
            )
            return

    # Parameterized batch INSERT fallback (SQLite / generic SQLAlchemy)
    qualified = f"{schema_name}.{table_name}" if dialect_name != "sqlite" else table_name
    cols_sql = ", ".join(columns)
    params_sql = ", ".join(f":p{i}" for i in range(len(columns)))
    stmt = text(f"INSERT INTO {qualified} ({cols_sql}) VALUES ({params_sql})")

    chunk_size = 500
    for i in range(0, len(records), chunk_size):
        chunk = [
            {f"p{j}": val for j, val in enumerate(row)}
            for row in records[i : i + chunk_size]
        ]
        await conn.execute(stmt, chunk)


async def load_prepared_tables(
    target_schema: str,
    prepared_tables: list[PreparedTable],
    *,
    engine: AsyncEngine | None = None,
) -> list[TableLoadSummary]:
    """Create schema/tables/indexes and bulk-load PreparedTables inside a transaction."""
    target_engine = engine or analytics_engine
    dialect_name = target_engine.dialect.name
    _validate_ident(target_schema)

    summaries: list[TableLoadSummary] = []

    async with target_engine.begin() as conn:
        if dialect_name == "postgresql":
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {target_schema}"))

        for item in prepared_tables:
            ddl, index_ddls = _build_create_table_sql(
                target_schema,
                item.spec,
                dialect_name=dialect_name,
            )
            await conn.execute(text(ddl))

            df = item.dataframe
            cols = df.columns
            records = list(df.iter_rows())

            await _bulk_insert_rows(
                conn,
                schema_name=target_schema,
                table_name=item.spec.table_name,
                columns=cols,
                records=records,
                dialect_name=dialect_name,
            )

            for idx_sql in index_ddls:
                await conn.execute(text(idx_sql))

            summaries.append(
                TableLoadSummary(
                    table_name=item.spec.table_name,
                    role=item.spec.role,
                    rows_loaded=df.height,
                    quarantined_rows=item.quarantined_rows,
                )
            )
            logger.info(
                "table_loaded",
                schema=target_schema,
                table=item.spec.table_name,
                rows=df.height,
                quarantined=item.quarantined_rows,
            )

    return summaries
