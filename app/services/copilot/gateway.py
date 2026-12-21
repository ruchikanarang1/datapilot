from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from enum import Enum
from typing import Any, Callable, Coroutine

from langchain_google_genai import ChatGoogleGenerativeAI

from app.core.config import settings
from app.services.copilot.telemetry import configure_telemetry


class RateLimitExceeded(RuntimeError):
    """Raised when sliding-window rate limit is exceeded."""


class CircuitOpenError(RuntimeError):
    """Raised when the LLM Circuit Breaker is OPEN."""


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter."""

    def __init__(self, *, max_requests: int = 30, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()

    def check_and_record(self) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= self.max_requests:
            raise RateLimitExceeded(
                f"Rate limit exceeded ({self.max_requests} requests per {int(self.window_seconds)}s)."
            )
        self._timestamps.append(now)


class CircuitBreaker:
    """Three-state circuit breaker (CLOSED -> OPEN -> HALF_OPEN) for LLM calls."""

    def __init__(self, *, failure_threshold: int = 5, recovery_seconds: float = 30.0) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self.state = CircuitState.CLOSED
        self.consecutive_failures = 0
        self.opened_at: float = 0.0

    def allow_request(self) -> None:
        if self.state == CircuitState.OPEN:
            if (time.monotonic() - self.opened_at) >= self.recovery_seconds:
                self.state = CircuitState.HALF_OPEN
            else:
                raise CircuitOpenError(
                    "LLM Circuit Breaker is OPEN due to repeated upstream failures. Please retry shortly."
                )

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.state = CircuitState.CLOSED

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.failure_threshold or self.state == CircuitState.HALF_OPEN:
            self.state = CircuitState.OPEN
            self.opened_at = time.monotonic()


class ModelGateway:
    """Routes between Light and Heavy LLMs with timeout, exponential backoff retry, rate limit, and circuit breaker."""

    def __init__(self) -> None:
        from app.services.llm import build_chat_llm

        configure_telemetry()
        self.light_model_name = settings.GEMINI_MODEL
        self.heavy_model_name = settings.HEAVY_GEMINI_MODEL
        self.light_llm = build_chat_llm(self.light_model_name)
        self.heavy_llm = (
            self.light_llm
            if self.heavy_model_name == self.light_model_name
            else build_chat_llm(self.heavy_model_name)
        )
        self._use_vertex = settings.USE_VERTEX_AI or (
            bool(settings.GOOGLE_CLOUD_PROJECT) and not settings.GOOGLE_API_KEY
        )
        self._has_global_fallback = (
            self._use_vertex
            and settings.GOOGLE_CLOUD_LOCATION != settings.GOOGLE_CLOUD_FALLBACK_LOCATION
        )
        self.light_global_llm = (
            build_chat_llm(self.light_model_name, location=settings.GOOGLE_CLOUD_FALLBACK_LOCATION)
            if self._has_global_fallback
            else None
        )
        self.heavy_global_llm = (
            build_chat_llm(self.heavy_model_name, location=settings.GOOGLE_CLOUD_FALLBACK_LOCATION)
            if self._has_global_fallback
            else None
        )
        self.rate_limiter = SlidingWindowRateLimiter(max_requests=30, window_seconds=60.0)
        self.circuit_breaker = CircuitBreaker(failure_threshold=5, recovery_seconds=30.0)

    def select_tier(self, message: str) -> str:
        """Route complex multi-step analytical queries to 'heavy' and simple ops to 'light'."""
        lower = message.lower()
        complex_cues = ("compare", "correlation", "cohort", "yoy", "mom", "why did", "breakdown by")
        return "heavy" if (len(message) > 160 or any(c in lower for c in complex_cues)) else "light"

    async def invoke_with_resilience(
        self,
        fn_factory: Callable[[ChatGoogleGenerativeAI], Coroutine[Any, Any, Any]],
        *,
        tier: str = "light",
        timeout_seconds: float = 25.0,
        max_retries: int = 2,
    ) -> tuple[Any, str]:
        """Execute an LLM call with rate limiting, circuit breaker, timeout, retry, and heavy->light fallback."""
        self.rate_limiter.check_and_record()
        self.circuit_breaker.allow_request()

        models_to_try = (
            [(self.heavy_model_name, self.heavy_llm), (self.light_model_name, self.light_llm)]
            if tier == "heavy" and self.heavy_model_name != self.light_model_name
            else [(self.light_model_name, self.light_llm)]
        )
        if self.heavy_global_llm is not None and tier == "heavy":
            models_to_try.append((f"{self.heavy_model_name}@global", self.heavy_global_llm))
        if self.light_global_llm is not None:
            models_to_try.append((f"{self.light_model_name}@global", self.light_global_llm))

        last_exc: Exception | None = None
        for model_name, client in models_to_try:
            for attempt in range(max_retries + 1):
                try:
                    result = await asyncio.wait_for(fn_factory(client), timeout=timeout_seconds)
                    self.circuit_breaker.record_success()
                    return result, model_name
                except Exception as exc:
                    last_exc = exc
                    if attempt < max_retries:
                        backoff = (0.6 * (2 ** attempt)) + random.uniform(0.0, 0.3)
                        await asyncio.sleep(backoff)

        self.circuit_breaker.record_failure()
        raise last_exc  # type: ignore[misc]


model_gateway = ModelGateway()
