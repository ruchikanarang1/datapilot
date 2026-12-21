import time
from contextlib import asynccontextmanager
from uuid import uuid4

import structlog

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from sqlalchemy import text

from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.connections import router as connections_router
from app.api.dashboards import router as dashboards_router
from app.api.google_drive import router as google_drive_router
from app.api.ingestion import router as ingestion_router
from app.api.tally import router as tally_router
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.engine import app_engine as engine
from app.db.engine import analytics_engine, analytics_reader_engine
from app.services.connections import connection_registry
from app.services.integrations.google_drive_store import google_drive_store
from app.services.integrations.google_drive_sync import google_drive_sync_worker
from app.services.tally_sync import initialize_tally_sync_store
from app.services.copilot.telemetry import configure_telemetry, flush_langfuse


configure_logging(settings.LOG_LEVEL)

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):

    logger.info("application_starting")
    configure_telemetry()

    # Verify database connectivity (warn instead of crashing so external DB connections still work)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        logger.info("database_connected")
    except Exception as exc:
        logger.warning("default_database_unavailable_at_startup", error=str(exc))

    try:
        await initialize_tally_sync_store()
        logger.info("tally_sync_store_ready")
    except Exception as exc:
        logger.warning("tally_sync_store_initialization_failed", error=str(exc))

    try:
        recovered = await google_drive_store.recover_stuck_syncing()
        google_drive_sync_worker.start()
        logger.info("google_drive_sync_worker_started", recovered_stuck=recovered)
    except Exception as exc:
        logger.warning("google_drive_sync_worker_start_failed", error=str(exc))

    yield

    await google_drive_sync_worker.stop()

    await engine.dispose()
    await analytics_engine.dispose()
    await analytics_reader_engine.dispose()
    await connection_registry.dispose_all()
    flush_langfuse()

    logger.info("application_shutdown")


app = FastAPI(

    title=settings.APP_NAME,

    description="Autonomous AI Data Analyst",

    version="0.1.0",

    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(connections_router)
app.include_router(google_drive_router)
app.include_router(ingestion_router)
app.include_router(tally_router)
app.include_router(dashboards_router)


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
