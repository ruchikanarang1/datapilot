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
    GOOGLE_API_KEY: str
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    # Authentication & OIDC
    JWT_SECRET_KEY: str = "change-me-in-production-use-32-plus-bytes"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    COOKIE_SECURE: bool = False  # Set True in HTTPS production
    GOOGLE_OAUTH_CLIENT_ID: str | None = None
    GOOGLE_OAUTH_CLIENT_SECRET: str | None = None
    GOOGLE_OAUTH_REDIRECT_URI: str = "http://localhost:5173/api/auth/google/callback"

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