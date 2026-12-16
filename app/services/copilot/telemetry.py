from __future__ import annotations

import os
from typing import Any

import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)

_configured = False


def is_langfuse_enabled() -> bool:
    return bool(settings.LANGFUSE_PUBLIC_KEY and settings.LANGFUSE_SECRET_KEY)


def configure_telemetry() -> dict[str, bool]:
    """Configure Langfuse environment variables at application startup."""
    global _configured
    if not _configured and is_langfuse_enabled():
        os.environ.setdefault("LANGFUSE_PUBLIC_KEY", settings.LANGFUSE_PUBLIC_KEY or "")
        os.environ.setdefault("LANGFUSE_SECRET_KEY", settings.LANGFUSE_SECRET_KEY or "")
        os.environ.setdefault("LANGFUSE_HOST", settings.LANGFUSE_HOST)
        logger.info("langfuse_telemetry_enabled", host=settings.LANGFUSE_HOST)
        _configured = True

    return {"langfuse_enabled": is_langfuse_enabled()}


def get_langfuse_callbacks() -> list[Any]:
    """Return Langfuse CallbackHandler for LangChain / LangGraph invocations."""
    if not is_langfuse_enabled():
        return []
    try:
        from langfuse.langchain import CallbackHandler  # type: ignore[import-not-found]

        return [CallbackHandler()]
    except Exception:
        try:
            from langfuse.callback import CallbackHandler  # type: ignore[import-not-found]

            return [CallbackHandler()]
        except Exception as exc:
            logger.warning("langfuse_callback_init_failed", error=str(exc))
            return []


def flush_langfuse() -> None:
    """Flush pending Langfuse traces on application shutdown."""
    if not is_langfuse_enabled():
        return
    try:
        from langfuse import get_client  # type: ignore[import-not-found]

        get_client().flush()
    except Exception:
        pass
