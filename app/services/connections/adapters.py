from __future__ import annotations

from urllib.parse import parse_qs, quote_plus, urlencode, urlparse, urlunparse

from app.schemas.connection import ConnectionCreateRequest, DatabaseDialect

_DRIVER_MAP: dict[DatabaseDialect, str] = {
    DatabaseDialect.POSTGRESQL: "postgresql+asyncpg",
    DatabaseDialect.MYSQL: "mysql+aiomysql",
    DatabaseDialect.MSSQL: "mssql+aioodbc",
    DatabaseDialect.SQLITE: "sqlite+aiosqlite",
    DatabaseDialect.DUCKDB: "duckdb",
}

_DEFAULT_PORTS: dict[DatabaseDialect, int | None] = {
    DatabaseDialect.POSTGRESQL: 5432,
    DatabaseDialect.MYSQL: 3306,
    DatabaseDialect.MSSQL: 1433,
    DatabaseDialect.SQLITE: None,
    DatabaseDialect.DUCKDB: None,
}

_SQLGLOT_DIALECT_MAP: dict[DatabaseDialect, str] = {
    DatabaseDialect.POSTGRESQL: "postgres",
    DatabaseDialect.MYSQL: "mysql",
    DatabaseDialect.MSSQL: "tsql",
    DatabaseDialect.SQLITE: "sqlite",
    DatabaseDialect.DUCKDB: "duckdb",
}


def get_sqlglot_dialect(dialect: DatabaseDialect) -> str:
    """Return the sqlglot dialect identifier for a DatabaseDialect."""
    return _SQLGLOT_DIALECT_MAP[dialect]


def _normalize_url_override(raw_url: str, dialect: DatabaseDialect) -> str:
    """Normalize pasted cloud URIs (e.g., postgres:// -> postgresql+asyncpg://) and strip sslmode for asyncpg."""
    parsed = urlparse(raw_url.strip())
    scheme = parsed.scheme.lower()

    if dialect == DatabaseDialect.POSTGRESQL and scheme in ("postgres", "postgresql", "postgresql+psycopg2", "postgresql+psycopg"):
        scheme = "postgresql+asyncpg"
    elif dialect == DatabaseDialect.MYSQL and scheme in ("mysql", "mysql+pymysql"):
        scheme = "mysql+aiomysql"

    # asyncpg rejects ?sslmode=require in the query string; SSL is passed via connect_args instead.
    if scheme == "postgresql+asyncpg" and parsed.query:
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs.pop("sslmode", None)
        new_query = urlencode(qs, doseq=True)
        parsed = parsed._replace(scheme=scheme, query=new_query)
    else:
        parsed = parsed._replace(scheme=scheme)

    return urlunparse(parsed)


def detect_cloud_warnings(url: str) -> list[str]:
    """Detect common Supabase / cloud Postgres gotchas (e.g., IPv6-only direct host)."""
    warnings: list[str] = []
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("db.") and host.endswith(".supabase.co"):
        warnings.append(
            "Detected Supabase Direct Connection host (IPv6 by default). "
            "If connection fails on IPv4-only networks, use the Supabase Session Pooler URI "
            "(*.pooler.supabase.com:5432) instead."
        )
    return warnings


def build_connect_args(url: str, dialect: DatabaseDialect, *, read_only: bool) -> dict:
    """Build driver-specific connect_args for SSL and read-only session enforcement."""
    if dialect != DatabaseDialect.POSTGRESQL:
        return {}

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    is_local = host in ("localhost", "127.0.0.1", "::1", "")

    connect_args: dict = {}
    if not is_local:
        # Cloud Postgres (Supabase, Neon, RDS, Render) requires SSL.
        connect_args["ssl"] = "require"

    if read_only:
        # Enforces SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY on every pooled connection.
        connect_args["server_settings"] = {"default_transaction_read_only": "on"}

    return connect_args


def build_connection_url(config: ConnectionCreateRequest) -> str:
    """Build a SQLAlchemy async connection URL from a ConnectionCreateRequest."""
    if config.url_override:
        return _normalize_url_override(config.url_override, config.dialect)

    scheme = _DRIVER_MAP[config.dialect]

    if config.dialect in (DatabaseDialect.SQLITE, DatabaseDialect.DUCKDB):
        return f"{scheme}:///{config.database}"

    if not config.host:
        raise ValueError(f"host is required for dialect '{config.dialect.value}'")

    port = config.port or _DEFAULT_PORTS[config.dialect]
    auth = ""
    if config.username:
        user = quote_plus(config.username)
        if config.password:
            auth = f"{user}:{quote_plus(config.password)}@"
        else:
            auth = f"{user}@"

    host_port = f"{config.host}:{port}" if port else config.host
    url = f"{scheme}://{auth}{host_port}/{config.database}"

    if config.dialect == DatabaseDialect.MSSQL:
        url += "?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes"

    return url
