from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.engine import analytics_engine


async def inspect_database(
    engine: AsyncEngine | None = None,
    allowed_schemas: tuple[str, ...] | list[str] = ("public",),
):
    target_engine = engine or analytics_engine
    schema_allowlist = tuple(allowed_schemas)

    async with target_engine.connect() as connection:

        def extract_schema(sync_connection):

            inspector = inspect(sync_connection)

            schema = {}

            schemas = inspector.get_schema_names()

            for schema_name in schemas:

                if schema_allowlist and schema_name not in schema_allowlist:
                    continue

                tables = inspector.get_table_names(
                    schema=schema_name
                )

                for table_name in tables:

                    columns = inspector.get_columns(
                        table_name,
                        schema=schema_name
                    )

                    foreign_keys = inspector.get_foreign_keys(
                        table_name,
                        schema=schema_name
                    )

                    primary_keys = inspector.get_pk_constraint(
                        table_name,
                        schema=schema_name
                    )

                    indexes = inspector.get_indexes(
                        table_name,
                        schema=schema_name
                    )

                    schema[table_name] = {

                        "schema": schema_name,

                        "columns": [

                            {
                                "name": col["name"],
                                "type": str(col["type"]),
                                "nullable": col["nullable"],
                                "default": str(col["default"])
                                if col["default"] is not None
                                else None
                            }

                            for col in columns
                        ],

                        "primary_keys": (
                            primary_keys.get("constrained_columns")
                            or []
                        ),

                        "foreign_keys": foreign_keys,

                        "indexes": indexes
                    }

            return schema

        return await connection.run_sync(
            extract_schema
        )