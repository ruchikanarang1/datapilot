import re

from sqlalchemy import text

from app.db.engine import analytics_reader_engine
from app.services.sql_validator import (
    validate_sql,
    MAX_ROWS,
)

_SAFE_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


async def execute_sql(query: str, *, target_schema: str | None = None):

    # 1. Validate query
    safe_query = validate_sql(query)

    # 2. Connect using restricted database credentials
    async with analytics_reader_engine.begin() as connection:
        if (
            target_schema
            and target_schema != "public"
            and analytics_reader_engine.dialect.name == "postgresql"
            and _SAFE_SCHEMA_RE.match(target_schema)
        ):
            await connection.execute(
                text(f'SET LOCAL search_path TO "{target_schema}", public')
            )

        # 3. Execute validated SQL
        result = await connection.execute(text(safe_query))

        # 4. Fetch bounded results
        rows = result.mappings().fetchmany(MAX_ROWS)

        # 5. Extract column names
        columns = list(result.keys())

        # 6. Return structured result
        return {
            "columns": columns,
            "rows": [dict(row) for row in rows],
            "row_count": len(rows),
        }
