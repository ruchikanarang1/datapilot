from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):

    APP_NAME: str = "DataPilot"
    APP_ENV: str = "development"
    DEBUG: bool = False

    DATABASE_URL: str
    ANALYTICS_DATABASE_URL: str
    ANALYTICS_READER_DATABASE_URL: str

    LOG_LEVEL: str = "INFO"
    GOOGLE_API_KEY: str | None = None
    GEMINI_MODEL: str = "gemini-3.1-flash-lite"
    HEAVY_GEMINI_MODEL: str = "gemini-3.5-flash"

    # Vertex AI (optional alternative or alongside GOOGLE_API_KEY)
    USE_VERTEX_AI: bool = False
    GOOGLE_CLOUD_PROJECT: str | None = None
    GOOGLE_CLOUD_LOCATION: str = "us-central1"
    GOOGLE_CLOUD_FALLBACK_LOCATION: str = "global"
    GOOGLE_APPLICATION_CREDENTIALS: str | None = None

    # Authentication & OIDC
    JWT_SECRET_KEY: str = "change-me-in-production-use-32-plus-bytes"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    COOKIE_SECURE: bool = False  # Set True in HTTPS production
    GOOGLE_OAUTH_CLIENT_ID: str | None = None
    GOOGLE_OAUTH_CLIENT_SECRET: str | None = None
    GOOGLE_OAUTH_REDIRECT_URI: str = "http://localhost:5173/api/auth/google/callback"

    # Google Drive + Sheets Integration (separate from login OIDC)
    GOOGLE_DRIVE_CLIENT_ID: str | None = None
    GOOGLE_DRIVE_CLIENT_SECRET: str | None = None
    GOOGLE_DRIVE_REDIRECT_URI: str = "http://localhost:5173/api/integrations/google/callback"
    GOOGLE_DRIVE_TOKEN_KEY: str | None = None
    GOOGLE_DRIVE_WEBHOOK_URL: str | None = None
    GOOGLE_DRIVE_WEBHOOK_SECRET: str | None = None
    GOOGLE_SHEETS_SYNC_DEBOUNCE_SECONDS: float = 5.0
    GOOGLE_SHEETS_SYNC_BATCH_SIZE: int = 10
    GOOGLE_SHEETS_SYNC_MAX_CONCURRENCY: int = 3
    GOOGLE_SHEETS_MAX_CELLS: int = 500_000
    GOOGLE_SHEETS_MAX_ROWS_PER_TAB: int = 100_000
    GOOGLE_SHEETS_MAX_COLS_PER_TAB: int = 200

    # Observability: Langfuse
    LANGFUSE_PUBLIC_KEY: str | None = None
    LANGFUSE_SECRET_KEY: str | None = None
    LANGFUSE_HOST: str = "https://cloud.langfuse.com"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()