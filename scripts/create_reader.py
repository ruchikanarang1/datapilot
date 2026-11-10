import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings


async def create_reader():

    engine = create_async_engine(
        settings.ANALYTICS_DATABASE_URL
    )

    async with engine.begin() as connection:

        await connection.execute(text("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT FROM pg_catalog.pg_roles
                    WHERE rolname = 'datapilot_reader'
                ) THEN
                    CREATE ROLE datapilot_reader
                    LOGIN PASSWORD 'reader_dev_password';
                END IF;
            END
            $$;
        """))

        await connection.execute(text("""
            ALTER ROLE datapilot_reader
            PASSWORD 'reader_dev_password';
        """))

        await connection.execute(text("""
            GRANT CONNECT ON DATABASE company_analytics
            TO datapilot_reader;
        """))

        await connection.execute(text("""
            GRANT USAGE ON SCHEMA public
            TO datapilot_reader;
        """))

        await connection.execute(text("""
            GRANT SELECT ON ALL TABLES IN SCHEMA public
            TO datapilot_reader;
        """))

        await connection.execute(text("""
            ALTER DEFAULT PRIVILEGES
            FOR ROLE analytics_admin
            IN SCHEMA public
            GRANT SELECT ON TABLES TO datapilot_reader;
        """))

        await connection.execute(text("""
            ALTER ROLE datapilot_reader
            SET default_transaction_read_only = on;
        """))

        await connection.execute(text("""
            ALTER ROLE datapilot_reader
            SET statement_timeout = '5000ms';
        """))

        await connection.execute(text("""
            ALTER ROLE datapilot_reader
            SET lock_timeout = '1000ms';
        """))

    await engine.dispose()

    print("Read-only database role created!")


if __name__ == "__main__":
    asyncio.run(create_reader())