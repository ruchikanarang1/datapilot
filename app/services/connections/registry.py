from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import structlog
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db.engine import app_engine
from app.schemas.connection import (
    ConnectionCreateRequest,
    ConnectionInfo,
    ConnectionTestResult,
    DatabaseDialect,
)
from app.services.connections.adapters import (
    build_connect_args,
    build_connection_url,
    detect_cloud_warnings,
    get_sqlglot_dialect,
)

logger = structlog.get_logger(__name__)


@dataclass
class RegisteredConnection:
    info: ConnectionInfo
    url: str
    engine: AsyncEngine


class ConnectionRegistry:
    """Thread-safe in-memory registry for external database connections."""

    def __init__(self) -> None:
        self._connections: dict[str, RegisteredConnection] = {}

    def _create_engine(self, config: ConnectionCreateRequest, url: str) -> AsyncEngine:
        kwargs: dict = {"pool_pre_ping": True}
        if config.dialect not in (DatabaseDialect.SQLITE, DatabaseDialect.DUCKDB):
            kwargs.update({"pool_size": 3, "max_overflow": 5})
        connect_args = build_connect_args(url, config.dialect, read_only=config.read_only)
        if connect_args:
            kwargs["connect_args"] = connect_args
        return create_async_engine(url, **kwargs)

    async def register(
        self,
        config: ConnectionCreateRequest,
        *,
        verify: bool = True,
    ) -> tuple[ConnectionInfo, ConnectionTestResult | None]:
        """Register a new external database connection and optionally verify connectivity."""
        url = build_connection_url(config)
        engine = self._create_engine(config, url)
        connection_id = f"conn_{uuid4().hex[:12]}"

        test_result: ConnectionTestResult | None = None
        if verify:
            warnings = detect_cloud_warnings(url)
            test_result = await self.test_engine(
                engine=engine,
                dialect=config.dialect,
                connection_id=connection_id,
                warnings=warnings,
            )
            if not test_result.ok:
                await engine.dispose()
                raise ConnectionError(
                    test_result.error or "Failed to connect to external database."
                )

        info = ConnectionInfo(
            connection_id=connection_id,
            name=config.name,
            dialect=config.dialect,
            database=config.database,
            read_only=config.read_only,
            allowed_schemas=config.allowed_schemas,
            created_at=datetime.now(timezone.utc),
        )
        self._connections[connection_id] = RegisteredConnection(
            info=info,
            url=url,
            engine=engine,
        )
        await self.persist_connection(info, url)
        logger.info(
            "external_connection_registered",
            connection_id=connection_id,
            dialect=config.dialect.value,
            name=config.name,
        )
        return info, test_result

    async def test_engine(
        self,
        engine: AsyncEngine,
        dialect: DatabaseDialect,
        connection_id: str | None = None,
        warnings: list[str] | None = None,
    ) -> ConnectionTestResult:
        """Execute SELECT 1 and list schemas on the given AsyncEngine."""
        start = time.perf_counter()
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                schemas = await conn.run_sync(
                    lambda sync_conn: inspect(sync_conn).get_schema_names()
                )
            latency_ms = round((time.perf_counter() - start) * 1000, 2)
            return ConnectionTestResult(
                connection_id=connection_id,
                ok=True,
                dialect=dialect,
                latency_ms=latency_ms,
                schemas=schemas,
                warnings=warnings or [],
            )
        except Exception as exc:
            logger.warning("connection_test_failed", dialect=dialect.value, error=str(exc))
            return ConnectionTestResult(
                connection_id=connection_id,
                ok=False,
                dialect=dialect,
                warnings=warnings or [],
                error=str(exc),
            )

    async def test_connection(self, connection_id: str) -> ConnectionTestResult:
        entry = self.get_entry(connection_id)
        return await self.test_engine(
            entry.engine,
            entry.info.dialect,
            connection_id=connection_id,
        )

    def get_entry(self, connection_id: str) -> RegisteredConnection:
        if connection_id not in self._connections:
            raise KeyError(f"Unknown connection_id: {connection_id}")
        return self._connections[connection_id]

    def get_engine(self, connection_id: str) -> AsyncEngine:
        return self.get_entry(connection_id).engine

    def get_sqlglot_dialect(self, connection_id: str) -> str:
        return get_sqlglot_dialect(self.get_entry(connection_id).info.dialect)

    def list_connections(self) -> list[ConnectionInfo]:
        return [entry.info for entry in self._connections.values()]

    async def remove(self, connection_id: str) -> None:
        entry = self._connections.pop(connection_id, None)
        if entry is not None:
            await entry.engine.dispose()
        try:
            async with app_engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM datapilot_connections WHERE connection_id = :id"),
                    {"id": connection_id},
                )
        except Exception:
            pass

    async def persist_connection(self, info: ConnectionInfo, url: str) -> None:
        try:
            async with app_engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS datapilot_connections (
                            connection_id TEXT PRIMARY KEY,
                            info_json TEXT NOT NULL,
                            url TEXT NOT NULL
                        )
                        """
                    )
                )
                await conn.execute(
                    text(
                        """
                        INSERT INTO datapilot_connections (connection_id, info_json, url)
                        VALUES (:id, :info_json, :url)
                        ON CONFLICT (connection_id) DO UPDATE
                        SET info_json = EXCLUDED.info_json, url = EXCLUDED.url
                        """
                    ),
                    {"id": info.connection_id, "info_json": info.model_dump_json(), "url": url},
                )
        except Exception as exc:
            logger.warning("connection_persist_skipped", connection_id=info.connection_id, error=str(exc))

    async def load_persisted(self) -> list[ConnectionInfo]:
        try:
            async with app_engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT connection_id, info_json, url FROM datapilot_connections")
                    )
                ).fetchall()
            for cid, info_json, url in rows:
                if cid not in self._connections:
                    info = ConnectionInfo.model_validate_json(info_json)
                    dummy_cfg = ConnectionCreateRequest(
                        name=info.name,
                        dialect=info.dialect,
                        database=info.database,
                        url_override=url,
                        read_only=info.read_only,
                        allowed_schemas=info.allowed_schemas,
                    )
                    self._connections[cid] = RegisteredConnection(
                        info=info,
                        url=url,
                        engine=self._create_engine(dummy_cfg, url),
                    )
        except Exception as exc:
            logger.debug("connection_load_skipped", error=str(exc))
        return self.list_connections()

    async def dispose_all(self) -> None:
        for entry in self._connections.values():
            await entry.engine.dispose()
        self._connections.clear()


connection_registry = ConnectionRegistry()
