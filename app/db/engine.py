from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings


app_engine = create_async_engine(
    settings.DATABASE_URL,
    pool_size=5,
    max_overflow=10,
    pool_pre_ping=True
)


analytics_engine = create_async_engine(
    settings.ANALYTICS_DATABASE_URL,
    pool_size=3,
    max_overflow=5,
    pool_pre_ping=True
)

analytics_reader_engine = create_async_engine(
    settings.ANALYTICS_READER_DATABASE_URL,
    pool_size=5,
    max_overflow=5,
    pool_pre_ping=True
)