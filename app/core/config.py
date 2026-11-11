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

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()