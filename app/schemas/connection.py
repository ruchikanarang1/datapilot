from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class DatabaseDialect(str, Enum):
    """Supported SQL dialects for Path A external database connections."""

    POSTGRESQL = "postgresql"
    MYSQL = "mysql"
    MSSQL = "mssql"
    SQLITE = "sqlite"
    DUCKDB = "duckdb"


class ConnectionCreateRequest(BaseModel):
    """Request payload to register an external database connection."""

    name: str = Field(..., min_length=1, max_length=100)
    dialect: DatabaseDialect
    host: str | None = None
    port: int | None = None
    database: str = Field(..., min_length=1)
    username: str | None = None
    password: str | None = None
    url_override: str | None = Field(
        default=None,
        description="Optional full SQLAlchemy URL; overrides host/port/user/password.",
    )
    read_only: bool = True
    allowed_schemas: list[str] = Field(default_factory=lambda: ["public"])


class ConnectionInfo(BaseModel):
    """Public metadata for a registered database connection (credentials excluded)."""

    connection_id: str
    name: str
    dialect: DatabaseDialect
    database: str
    read_only: bool
    allowed_schemas: list[str]
    created_at: datetime


class ConnectionTestResult(BaseModel):
    """Result of testing connectivity and introspecting available schemas."""

    connection_id: str | None = None
    ok: bool
    dialect: DatabaseDialect
    latency_ms: float | None = None
    schemas: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
