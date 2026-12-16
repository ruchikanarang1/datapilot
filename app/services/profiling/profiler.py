from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import structlog
from sqlalchemy import (
    MetaData,
    Table,
    inspect,
    text,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
)

from app.services.profiling.models import (
    ColumnProfile,
    ColumnStatistics,
    DatabaseProfile,
    ForeignKeyProfile,
    IndexProfile,
    TableProfile,
)
from app.services.profiling.policy import ProfilingPolicy
from app.services.profiling.sensitivity import is_likely_sensitive
from app.services.profiling.strategies import get_profiling_strategy

logger = structlog.get_logger(__name__)

NUMERIC_AND_TEMPORAL_TYPES = (
    Integer,
    SmallInteger,
    BigInteger,
    Numeric,
    Float,
    Date,
    DateTime,
)

SUPPORTED_SAMPLE_TYPES = (
    Boolean,
    Integer,
    SmallInteger,
    BigInteger,
    Numeric,
    Float,
    String,
    Enum,
    Date,
    DateTime,
)


def _is_sampleable(column) -> bool:
    column_type = column.type

    if isinstance(column_type, Text):
        return False

    if not isinstance(column_type, SUPPORTED_SAMPLE_TYPES):
        return False

    if isinstance(column_type, String):
        # Avoid sampling unbounded or very large strings.
        return column_type.length is not None and column_type.length <= 512

    return True


def _serialize(value: Any) -> str | None:
    if value is None:
        return None

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, Decimal):
        return str(value)

    return str(value)


def _calculate_column_statistics(
    column,
    rows: list[dict[str, Any]],
) -> ColumnStatistics:
    values = [row.get(column.name) for row in rows]
    sample_size = len(values)
    non_null_values = [value for value in values if value is not None]

    null_count = sample_size - len(non_null_values)
    distinct_count = len(set(non_null_values))

    uniqueness_ratio = (
        distinct_count / len(non_null_values) if non_null_values else None
    )

    minimum = None
    maximum = None

    if (
        non_null_values
        and isinstance(column.type, NUMERIC_AND_TEMPORAL_TYPES)
        and not isinstance(column.type, Boolean)
    ):
        minimum = _serialize(min(non_null_values))
        maximum = _serialize(max(non_null_values))

    return ColumnStatistics(
        sample_size=sample_size,
        null_count=null_count,
        null_rate=(null_count / sample_size if sample_size else None),
        distinct_count=distinct_count,
        uniqueness_ratio=uniqueness_ratio,
        minimum=minimum,
        maximum=maximum,
        statistics_are_sampled=True,
    )


def _reflect_table(sync_connection, schema: str, table_name: str):
    inspector = inspect(sync_connection)
    metadata = MetaData()

    table = Table(
        table_name,
        metadata,
        schema=schema,
        autoload_with=sync_connection,
    )

    pk = inspector.get_pk_constraint(
        table_name,
        schema=schema,
    )

    foreign_keys = inspector.get_foreign_keys(
        table_name,
        schema=schema,
    )

    indexes = inspector.get_indexes(
        table_name,
        schema=schema,
    )

    unique_constraints = inspector.get_unique_constraints(
        table_name,
        schema=schema,
    )

    unique_constraint_columns = [
        constraint["column_names"]
        for constraint in unique_constraints
        if constraint.get("column_names")
    ]

    return table, pk, foreign_keys, indexes, unique_constraint_columns


def _build_relationship_profiles(foreign_keys):
    return [
        ForeignKeyProfile(
            constrained_columns=(fk.get("constrained_columns") or []),
            referred_schema=fk.get("referred_schema"),
            referred_table=fk["referred_table"],
            referred_columns=(fk.get("referred_columns") or []),
        )
        for fk in foreign_keys
    ]


def _build_index_profiles(indexes):
    return [
        IndexProfile(
            name=index.get("name"),
            columns=[
                column
                for column in (index.get("column_names") or [])
                if column is not None
            ],
            unique=bool(index.get("unique", False)),
        )
        for index in indexes
    ]


async def profile_database(
    engine: AsyncEngine,
    policy: ProfilingPolicy,
) -> DatabaseProfile:
    dialect_name = engine.dialect.name
    strategy = get_profiling_strategy(dialect_name)

    warnings: list[str] = []
    table_profiles: list[TableProfile] = []

    if strategy is None:
        warnings.append(
            f"Schema discovery is available for {dialect_name}, "
            "but no tested statistical sampling strategy is configured."
        )

    async with engine.connect() as connection:
        async with connection.begin():
            if dialect_name == "postgresql":
                await connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                await connection.exec_driver_sql(
                    f"SET LOCAL statement_timeout = '{policy.statement_timeout_ms}ms'"
                )
                await connection.exec_driver_sql(
                    f"SET LOCAL lock_timeout = '{policy.lock_timeout_ms}ms'"
                )

                version_result = await connection.execute(
                    text("SELECT current_setting('server_version')")
                )
                database_version = version_result.scalar_one()
            else:
                database_version = None

            def discover(sync_connection):
                inspector = inspect(sync_connection)
                available_schemas = set(inspector.get_schema_names())
                discovered = []

                for schema in policy.schemas:
                    if schema not in available_schemas:
                        continue

                    table_names = inspector.get_table_names(schema=schema)
                    if policy.include_views:
                        table_names += inspector.get_view_names(schema=schema)

                    discovered.extend(
                        (schema, name) for name in sorted(set(table_names))
                    )

                return discovered

            discovered_tables = await connection.run_sync(discover)

            missing_schemas = set(policy.schemas) - set(
                await connection.run_sync(
                    lambda sync_conn: inspect(sync_conn).get_schema_names()
                )
            )

            for schema in sorted(missing_schemas):
                warnings.append(f"Requested schema is unavailable: {schema}")

            if len(discovered_tables) > policy.max_tables:
                warnings.append(
                    "Table discovery was capped by the profiling policy."
                )

            discovered_tables = discovered_tables[: policy.max_tables]

            for schema, table_name in discovered_tables:
                try:
                    async with connection.begin_nested():
                        table, pk, fks, indexes, unique_constraints = (
                            await connection.run_sync(
                                lambda sync_conn: _reflect_table(
                                    sync_conn,
                                    schema,
                                    table_name,
                                )
                            )
                        )

                        all_columns = list(table.columns)
                        columns = all_columns[: policy.max_columns_per_table]

                        if len(all_columns) > len(columns):
                            warnings.append(
                                f"{schema}.{table_name}: column metadata was capped."
                            )

                        primary_key_columns = pk.get("constrained_columns") or []
                        column_profiles = []
                        sampleable_columns = []

                        for column in columns:
                            sensitive = is_likely_sensitive(column.name)
                            sampleable = not sensitive and _is_sampleable(column)

                            if sensitive:
                                status = "skipped_sensitive"
                            elif not _is_sampleable(column):
                                status = "unsupported_type"
                            elif strategy is None:
                                status = "not_sampled"
                            elif (
                                len(sampleable_columns)
                                >= policy.max_sampled_columns_per_table
                            ):
                                status = "not_sampled"
                            else:
                                status = "not_sampled"
                                sampleable_columns.append(column)

                            column_profiles.append(
                                ColumnProfile(
                                    name=column.name,
                                    data_type=str(column.type),
                                    nullable=column.nullable,
                                    primary_key=(
                                        column.name in primary_key_columns
                                    ),
                                    sensitivity=(
                                        "likely_sensitive"
                                        if sensitive
                                        else "unknown"
                                    ),
                                    profiling_status=status,
                                )
                            )

                        rows: list[dict[str, Any]] = []
                        sampling_method = None

                        if strategy and sampleable_columns:
                            rows, sampling_method = await strategy.sample(
                                connection=connection,
                                table=table,
                                columns=sampleable_columns,
                                sample_rows=policy.sample_rows,
                                sample_percent=policy.postgres_sample_percent,
                            )

                            stats_by_name = {
                                column.name: column
                                for column in sampleable_columns
                            }

                            updated_profiles = []
                            for profile in column_profiles:
                                column = stats_by_name.get(profile.name)
                                if column is None:
                                    updated_profiles.append(profile)
                                    continue

                                updated_profiles.append(
                                    profile.model_copy(
                                        update={
                                            "profiling_status": "profiled",
                                            "statistics": (
                                                _calculate_column_statistics(
                                                    column,
                                                    rows,
                                                )
                                            ),
                                        }
                                    )
                                )

                            column_profiles = updated_profiles

                        sampled_count = len(rows)
                        statuses = {
                            column.profiling_status for column in column_profiles
                        }

                        if "failed" in statuses:
                            table_status = "partial"
                        elif "not_sampled" in statuses:
                            table_status = (
                                "partial" if sampled_count else "metadata_only"
                            )
                        elif sampled_count or not sampleable_columns:
                            table_status = "completed"
                        else:
                            table_status = "metadata_only"

                        table_profiles.append(
                            TableProfile(
                                schema_name=schema,
                                name=table_name,
                                columns=column_profiles,
                                primary_key=primary_key_columns,
                                unique_constraints=unique_constraints,
                                foreign_keys=_build_relationship_profiles(fks),
                                indexes=_build_index_profiles(indexes),
                                sample_size=sampled_count,
                                sampling_method=sampling_method,
                                profiling_status=table_status,
                            )
                        )

                        logger.info(
                            "database_table_profiled",
                            schema=schema,
                            table=table_name,
                            sample_size=sampled_count,
                            sampling_method=sampling_method,
                            status=table_status,
                        )

                except SQLAlchemyError as exc:
                    warnings.append(
                        f"Could not profile {schema}.{table_name}. "
                        f"Database error type: {type(exc).__name__}."
                    )
                    logger.warning(
                        "database_table_profiling_failed",
                        schema=schema,
                        table=table_name,
                        error_type=type(exc).__name__,
                    )

    total_columns = sum(len(table.columns) for table in table_profiles)

    return DatabaseProfile(
        profile_id=str(uuid4()),
        database_dialect=dialect_name,
        database_version=database_version,
        schemas=list(policy.schemas),
        tables=table_profiles,
        created_at=datetime.now(timezone.utc),
        profiling_status=("partial" if warnings else "completed"),
        warnings=warnings,
        total_tables=len(table_profiles),
        total_columns=total_columns,
    )