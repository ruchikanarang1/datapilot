from __future__ import annotations

import math
import time
from collections import deque
from datetime import datetime, timezone
from uuid import uuid4

import structlog
from pydantic import BaseModel

from app.services.copilot.gateway import model_gateway
from app.services.copilot.telemetry import is_langfuse_enabled

logger = structlog.get_logger(__name__)

# Approximate per-1M token pricing (USD) for cost estimation
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.075, 0.30),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 5.00),
}


def estimate_tokens(text: str) -> int:
    """Fast ~4 chars/token estimator when provider metadata is absent."""
    return max(1, math.ceil(len(text or "") / 4))


def estimate_cost_usd(model_name: str, input_tokens: int, output_tokens: int) -> float:
    in_price, out_price = _MODEL_PRICING_PER_1M.get(model_name, (0.10, 0.40))
    return round((input_tokens / 1_000_000) * in_price + (output_tokens / 1_000_000) * out_price, 6)


class ChatTrace(BaseModel):
    trace_id: str
    timestamp: datetime
    question: str
    intent: str
    model_used: str
    cache_hit: str  # none | exact | semantic
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    latency_ms: float
    status: str  # ok | blocked | error
    error: str | None = None


class CopilotMetrics(BaseModel):
    total_requests: int
    requests_per_second: float
    p50_latency_ms: float
    p95_latency_ms: float
    cache_hit_rate: float
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    error_rate: float
    circuit_breaker_state: str
    langfuse_enabled: bool = False
    recent_traces: list[ChatTrace]


class ObservabilityStore:
    """Tracks every Copilot trace and computes live P50/P95, RPS, token, and cost metrics."""

    def __init__(self, *, max_traces: int = 1000) -> None:
        self._traces: deque[ChatTrace] = deque(maxlen=max_traces)
        self._request_times: deque[float] = deque(maxlen=max_traces)

    def record(
        self,
        *,
        question: str,
        intent: str,
        model_used: str,
        cache_hit: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: float,
        status: str = "ok",
        error: str | None = None,
    ) -> ChatTrace:
        cost = 0.0 if cache_hit != "none" else estimate_cost_usd(model_used, input_tokens, output_tokens)
        trace = ChatTrace(
            trace_id=f"tr_{uuid4().hex[:12]}",
            timestamp=datetime.now(timezone.utc),
            question=question,
            intent=intent,
            model_used=model_used,
            cache_hit=cache_hit,
            input_tokens=0 if cache_hit != "none" else input_tokens,
            output_tokens=0 if cache_hit != "none" else output_tokens,
            estimated_cost_usd=cost,
            latency_ms=round(latency_ms, 2),
            status=status,
            error=error,
        )
        self._traces.append(trace)
        self._request_times.append(time.monotonic())
        logger.info(
            "copilot_trace",
            trace_id=trace.trace_id,
            intent=intent,
            model=model_used,
            cache_hit=cache_hit,
            latency_ms=trace.latency_ms,
            cost_usd=cost,
            status=status,
        )
        return trace

    def get_metrics(self) -> CopilotMetrics:
        traces = list(self._traces)
        total = len(traces)
        if total == 0:
            return CopilotMetrics(
                total_requests=0,
                requests_per_second=0.0,
                p50_latency_ms=0.0,
                p95_latency_ms=0.0,
                cache_hit_rate=0.0,
                total_input_tokens=0,
                total_output_tokens=0,
                total_cost_usd=0.0,
                error_rate=0.0,
                circuit_breaker_state=model_gateway.circuit_breaker.state.value,
                langfuse_enabled=is_langfuse_enabled(),
                recent_traces=[],
            )

        latencies = sorted(t.latency_ms for t in traces)
        p50 = latencies[int(0.50 * (total - 1))]
        p95 = latencies[int(0.95 * (total - 1))]
        cache_hits = sum(1 for t in traces if t.cache_hit != "none")
        errors = sum(1 for t in traces if t.status == "error")

        now = time.monotonic()
        recent_reqs = [ts for ts in self._request_times if (now - ts) <= 60.0]
        rps = round(len(recent_reqs) / 60.0, 3)

        return CopilotMetrics(
            total_requests=total,
            requests_per_second=rps,
            p50_latency_ms=round(p50, 2),
            p95_latency_ms=round(p95, 2),
            cache_hit_rate=round(cache_hits / total, 4),
            total_input_tokens=sum(t.input_tokens for t in traces),
            total_output_tokens=sum(t.output_tokens for t in traces),
            total_cost_usd=round(sum(t.estimated_cost_usd for t in traces), 6),
            error_rate=round(errors / total, 4),
            circuit_breaker_state=model_gateway.circuit_breaker.state.value,
            langfuse_enabled=is_langfuse_enabled(),
            recent_traces=list(reversed(traces[-20:])),
        )


observability_store = ObservabilityStore()
