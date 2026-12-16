
from typing import Protocol, Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.schema import Table


class ProfilingStrategy(Protocol):

    async def sample(
        self,
        connection: AsyncConnection,
        table: Table,
        columns: list[Any],
        sample_rows: int,
        sample_percent: float,
    ) -> tuple[list[dict[str, Any]], str]:
        ...


class PostgreSQLProfilingStrategy:

    async def sample(
        self,
        connection: AsyncConnection,
        table: Table,
        columns: list[Any],
        sample_rows: int,
        sample_percent: float,
    ) -> tuple[list[dict[str, Any]], str]:

        # SYSTEM sampling reads selected physical table blocks.
        sampled_table = table.tablesample(
            func.system(sample_percent)
        )

        sampled_columns = [
            sampled_table.c[column.name]
            for column in columns
        ]

        statement = (
            select(*sampled_columns)
            .select_from(sampled_table)
            .limit(sample_rows)
        )

        result = await connection.execute(statement)

        rows = [
            dict(row)
            for row in result.mappings().all()
        ]

        if rows:
            return rows, "postgresql_tablesample_system"

        # Small tables can produce an empty TABLESAMPLE result.
        # Use a bounded prefix as a fallback and identify it explicitly.
        fallback = (
            select(*columns)
            .select_from(table)
            .limit(sample_rows)
        )

        result = await connection.execute(fallback)

        rows = [
            dict(row)
            for row in result.mappings().all()
        ]

        return rows, "bounded_prefix_fallback"


def get_profiling_strategy(
    dialect_name: str,
) -> ProfilingStrategy | None:

    strategies = {
        "postgresql": PostgreSQLProfilingStrategy,
    }

    strategy_class = strategies.get(dialect_name)

    return strategy_class() if strategy_class else None
