from sqlalchemy import text

from app.db.engine import analytics_reader_engine

from app.services.sql_validator import (
    validate_sql,
    MAX_ROWS
)


async def execute_sql(query: str):

    # 1. Validate query
    safe_query = validate_sql(query)

    # 2. Connect using restricted database credentials
    async with analytics_reader_engine.connect() as connection:

        # 3. Execute validated SQL
        result = await connection.execute(
            text(safe_query)
        )

        # 4. Fetch bounded results
        rows = result.mappings().fetchmany(MAX_ROWS)

        # 5. Extract column names
        columns = list(result.keys())

        # 6. Return structured result
        return {
            "columns": columns,
            "rows": [dict(row) for row in rows],
            "row_count": len(rows)
        }