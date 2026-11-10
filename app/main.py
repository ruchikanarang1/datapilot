import time
from contextlib import asynccontextmanager
from uuid import uuid4

import structlog

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from sqlalchemy import text

from app.core.config import settings
from app.core.logging import configure_logging
from app.db.engine import engine


configure_logging(settings.LOG_LEVEL)

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):

    logger.info("application_starting")

    # Verify database connectivity
    async with engine.connect() as connection:

        await connection.execute(text("SELECT 1"))

    logger.info("database_connected")

    yield

    await engine.dispose()

    logger.info("application_shutdown")


app = FastAPI(

    title=settings.APP_NAME,

    description="Autonomous AI Data Analyst",

    version="0.1.0",

    lifespan=lifespan,
)


@app.middleware("http")
async def request_logging(request: Request, call_next):

    request_id = request.headers.get(
        "X-Request-ID"
    ) or str(uuid4())

    structlog.contextvars.clear_contextvars()

    structlog.contextvars.bind_contextvars(
        request_id=request_id
    )

    start_time = time.perf_counter()

    status_code = 500

    try:

        response = await call_next(request)

        status_code = response.status_code

        response.headers["X-Request-ID"] = request_id

        return response

    finally:

        duration_ms = round(
            (time.perf_counter() - start_time) * 1000,
            2
        )

        logger.info(
            "http_request_completed",

            method=request.method,

            path=request.url.path,

            status_code=status_code,

            duration_ms=duration_ms,
        )

        structlog.contextvars.clear_contextvars()


@app.get("/")
async def root():

    return {
        "application": "DataPilot",

        "message": "Autonomous AI Data Analyst API",

        "status": "running"
    }


@app.get("/health/live")
async def liveness():

    return {
        "status": "alive"
    }


@app.get("/health/ready")
async def readiness():

    try:

        async with engine.connect() as connection:

            await connection.execute(text("SELECT 1"))

        return {
            "status": "ready",
            "database": "connected"
        }

    except Exception:

        logger.exception("readiness_check_failed")

        return JSONResponse(

            status_code=503,

            content={
                "status": "not_ready"
            }
        )