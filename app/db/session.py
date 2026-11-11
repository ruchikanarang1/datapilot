from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    AsyncSession,
)

from app.db.engine import engine


SessionLocal = async_sessionmaker(

    bind=engine,

    class_=AsyncSession,

    expire_on_commit=False,

    autoflush=False,
)


async def get_db():

    async with SessionLocal() as session:

        yield session