from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from app.schemas.dashboard import ChartPlan, ChartType, CustomChartRequest, DashboardSpec
from app.services.copilot.guardrails import (
    GuardrailViolation,
    validate_and_mask_input,
    validate_generated_sql_output,
)
from app.services.copilot.gateway import model_gateway
from app.services.copilot.observability import estimate_tokens, observability_store
from app.services.copilot.semantic_cache import semantic_cache
from app.services.dashboard.chart_builder import build_echarts_option
from app.services.dashboard.service import (
    _load_schema_context,
    _resolve_target_engine,
    _run_select,
    create_or_update_custom_dashboard,
    dashboard_store,
)
from app.services.dashboard.theme_engine import resolve_theme_from_text


class CopilotIntentType(str, Enum):
    ANSWER_QUESTION = "answer_question"
    ADD_CHART_OR_KPI = "add_chart_or_kpi"
    REMOVE_ITEM = "remove_item"
    EDIT_ITEM = "edit_item"
    RESTYLE_THEME = "restyle_theme"


class CopilotAction(BaseModel):
    intent: CopilotIntentType
    target_title_or_id: str | None = Field(
        default=None,
        description="For remove_item or edit_item: the chart/KPI title or ID to modify.",
    )
    new_title: str | None = None
    new_chart_type: ChartType | None = None
    new_col_span: int | None = None
    style_prompt: str | None = None
    sql_query: str | None = Field(
        default=None,
        description="For answer_question requiring data aggregation/lookup: a real SELECT query against actual tables. NEVER use SELECT 'literal text'.",
    )
    direct_answer: str | None = Field(
        default=None,
        description="For schema/overview questions ('what is this data about?', 'what tables exist?') answered directly from SCHEMA CONTEXT without SQL.",
    )
    reasoning: str = ""


def _extract_llm_text(content: Any) -> str:
    """Safely extract plain text from LangChain AIMessage.content (str or list of content blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        if parts:
            return "\n".join(p for p in parts if p).strip()
    return str(content)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    dashboard_id: str | None = None
    connection_id: str | None = None
    target_schema: str = "public"


class ChatResponse(BaseModel):
    reply: str
    intent: CopilotIntentType
    dashboard: DashboardSpec | None = None
    sql_used: str | None = None
    rows_preview: list[dict[str, Any]] = Field(default_factory=list)
    cache_hit: str = "none"
    model_used: str = ""
    trace_id: str = ""


def _match_item(items: list[Any], target: str | None) -> int | None:
    if not target:
        return None
    t_low = target.strip().lower()
    for idx, item in enumerate(items):
        item_id = getattr(item, "chart_id", getattr(item, "kpi_id", "")).lower()
        title = item.title.lower()
        if t_low == item_id or t_low == title or t_low in title:
            return idx
    return None


async def handle_copilot_chat(
    req: ChatRequest,
    *,
    engine_override: AsyncEngine | None = None,
) -> ChatResponse:
    """Production Copilot pipeline: Guardrails -> Cache -> Model Gateway -> Output Validation -> Observability."""
    t_start = time.perf_counter()

    # 1. Input Guardrails & PII Masking
    try:
        sanitized = validate_and_mask_input(req.message)
    except GuardrailViolation as exc:
        trace = observability_store.record(
            question="[BLOCKED_INPUT]",
            intent="blocked",
            model_used="guardrail",
            cache_hit="none",
            input_tokens=0,
            output_tokens=0,
            latency_ms=(time.perf_counter() - t_start) * 1000,
            status="blocked",
            error=str(exc),
        )
        raise ValueError(str(exc)) from exc

    clean_message = sanitized.sanitized_text

    dash = dashboard_store.get(req.dashboard_id) if req.dashboard_id else None
    if req.dashboard_id and dash is None:
        await dashboard_store.load_persisted()
        dash = dashboard_store.get(req.dashboard_id)

    conn_id = req.connection_id or (dash.connection_id if dash else None)
    target_schema = dash.target_schema if dash else req.target_schema
    cache_scope = f"{target_schema}:{dash.dashboard_id if dash else 'none'}"

    # 2. L1/L2 Semantic Cache Lookup (only for non-mutating Q&A hits)
    cached_resp, hit_type = semantic_cache.get(cache_scope, clean_message)
    if cached_resp is not None:
        latency_ms = (time.perf_counter() - t_start) * 1000
        trace = observability_store.record(
            question=clean_message,
            intent=cached_resp.intent.value,
            model_used=cached_resp.model_used or "cache",
            cache_hit=hit_type,
            input_tokens=0,
            output_tokens=0,
            latency_ms=latency_ms,
            status="ok",
        )
        return cached_resp.model_copy(
            update={"cache_hit": hit_type, "trace_id": trace.trace_id}
        )

    engine, dialect = _resolve_target_engine(conn_id, engine_override, target_schema)
    schema_context = ""
    try:
        schema_context = await _load_schema_context(engine, target_schema)
    except Exception:
        pass

    dash_summary = (
        {
            "title": dash.title,
            "theme": dash.theme.name,
            "kpis": [{"id": k.kpi_id, "title": k.title} for k in dash.kpis],
            "charts": [
                {"id": c.chart_id, "title": c.title, "type": c.chart_type.value}
                for c in dash.charts
            ],
        }
        if dash
        else None
    )

    system_prompt = f"""
    You are DataPilot Copilot. Classify the user's message into one `intent`:
    - `restyle_theme`: User wants to change colors, dark/light mode, or visual style.
    - `remove_item`: User wants to delete/remove a specific KPI card or chart from the dashboard.
    - `edit_item`: User wants to rename a chart/KPI, change chart type (e.g. bar -> donut), or resize (`col_span`).
    - `add_chart_or_kpi`: User wants to add a new chart or KPI card to the dashboard.
    - `answer_question`: User is asking a question about the data.
      * If it's a general/schema question ("what is this data about?", "what tables exist?"), set `sql_query: null` and write a clear answer in `direct_answer` based on `SCHEMA CONTEXT`.
      * If it requires numbers/rows, write a real {dialect} SELECT `sql_query` against actual tables (qualify tables with `{target_schema}.<table>` when target_schema is not `public` or `main`).
      * NEVER write `SELECT 'some text' AS ...` literal-only queries!
    """

    human_prompt = f"""
    USER MESSAGE: {clean_message}

    ACTIVE DASHBOARD: {json.dumps(dash_summary)}

    SCHEMA CONTEXT:
    {schema_context}
    """

    tier = model_gateway.select_tier(clean_message)
    in_tokens = estimate_tokens(system_prompt + human_prompt)

    try:
        action, model_used = await model_gateway.invoke_with_resilience(
            lambda client: client.with_structured_output(CopilotAction).ainvoke(
                [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
            ),
            tier=tier,
        )
    except Exception as exc:
        observability_store.record(
            question=clean_message,
            intent="error",
            model_used=tier,
            cache_hit="none",
            input_tokens=in_tokens,
            output_tokens=0,
            latency_ms=(time.perf_counter() - t_start) * 1000,
            status="error",
            error=str(exc),
        )
        raise

    def _finalize(resp: ChatResponse, *, cacheable: bool = False) -> ChatResponse:
        out_tokens = estimate_tokens(resp.reply + (resp.sql_used or ""))
        trace = observability_store.record(
            question=clean_message,
            intent=resp.intent.value,
            model_used=model_used,
            cache_hit="none",
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            latency_ms=(time.perf_counter() - t_start) * 1000,
            status="ok",
        )
        final = resp.model_copy(
            update={"model_used": model_used, "trace_id": trace.trace_id}
        )
        if cacheable:
            semantic_cache.set(cache_scope, clean_message, final)
        else:
            semantic_cache.invalidate_scope(cache_scope)
        return final

    # 3A. Restyle Theme
    if action.intent == CopilotIntentType.RESTYLE_THEME and dash is not None:
        theme = resolve_theme_from_text(action.style_prompt or clean_message, base=dash.theme)
        for idx, kpi in enumerate(dash.kpis):
            kpi.accent_color = theme.palette[idx % len(theme.palette)]
        for c in dash.charts:
            c_plan = ChartPlan(**c.model_dump(exclude={"columns", "rows", "row_count", "echarts_option", "error"}))
            c.echarts_option = build_echarts_option(c_plan, c.rows, theme)
        dash.theme = theme
        dash.updated_at = datetime.now(timezone.utc)
        dashboard_store.save(dash)
        await dashboard_store.persist(dash)
        return _finalize(
            ChatResponse(
                reply=f"Updated dashboard theme to '{theme.name}' ({theme.mode.value} mode).",
                intent=action.intent,
                dashboard=dash,
            )
        )

    # 3B. Remove Chart or KPI
    if action.intent == CopilotIntentType.REMOVE_ITEM and dash is not None:
        c_idx = _match_item(dash.charts, action.target_title_or_id)
        if c_idx is not None:
            removed = dash.charts.pop(c_idx)
            dash.updated_at = datetime.now(timezone.utc)
            dashboard_store.save(dash)
            await dashboard_store.persist(dash)
            return _finalize(
                ChatResponse(
                    reply=f"Removed chart '{removed.title}' from the dashboard.",
                    intent=action.intent,
                    dashboard=dash,
                )
            )
        k_idx = _match_item(dash.kpis, action.target_title_or_id)
        if k_idx is not None:
            removed_k = dash.kpis.pop(k_idx)
            dash.updated_at = datetime.now(timezone.utc)
            dashboard_store.save(dash)
            await dashboard_store.persist(dash)
            return _finalize(
                ChatResponse(
                    reply=f"Removed KPI card '{removed_k.title}' from the dashboard.",
                    intent=action.intent,
                    dashboard=dash,
                )
            )
        return _finalize(
            ChatResponse(
                reply=f"Could not find a chart or KPI matching '{action.target_title_or_id}'.",
                intent=action.intent,
                dashboard=dash,
            )
        )

    # 3C. Edit Chart or KPI
    if action.intent == CopilotIntentType.EDIT_ITEM and dash is not None:
        c_idx = _match_item(dash.charts, action.target_title_or_id)
        if c_idx is not None:
            chart = dash.charts[c_idx]
            if action.new_title:
                chart.title = action.new_title
            if action.new_chart_type:
                chart.chart_type = action.new_chart_type
            if action.new_col_span:
                chart.col_span = max(3, min(12, action.new_col_span))
            c_plan = ChartPlan(**chart.model_dump(exclude={"columns", "rows", "row_count", "echarts_option", "error"}))
            chart.echarts_option = build_echarts_option(c_plan, chart.rows, dash.theme)
            dash.updated_at = datetime.now(timezone.utc)
            dashboard_store.save(dash)
            await dashboard_store.persist(dash)
            return _finalize(
                ChatResponse(
                    reply=f"Updated chart '{chart.title}'.",
                    intent=action.intent,
                    dashboard=dash,
                )
            )
        k_idx = _match_item(dash.kpis, action.target_title_or_id)
        if k_idx is not None and action.new_title:
            dash.kpis[k_idx].title = action.new_title
            dash.updated_at = datetime.now(timezone.utc)
            dashboard_store.save(dash)
            await dashboard_store.persist(dash)
            return _finalize(
                ChatResponse(
                    reply=f"Renamed KPI card to '{action.new_title}'.",
                    intent=action.intent,
                    dashboard=dash,
                )
            )

    # 3D. Add Chart or KPI
    if action.intent == CopilotIntentType.ADD_CHART_OR_KPI:
        updated_dash = await create_or_update_custom_dashboard(
            CustomChartRequest(
                prompt=clean_message,
                dashboard_id=dash.dashboard_id if dash else None,
                connection_id=conn_id,
                target_schema=target_schema,
                style_prompt=action.style_prompt,
            ),
            engine_override=engine_override,
        )
        await dashboard_store.persist(updated_dash)
        return _finalize(
            ChatResponse(
                reply=f"Added to '{updated_dash.title}' ({len(updated_dash.kpis)} KPIs, {len(updated_dash.charts)} charts).",
                intent=action.intent,
                dashboard=updated_dash,
            )
        )

    # 3E. Answer Data Question (Direct Schema Answer or Output-Validated SQL Q&A)
    if action.direct_answer and not action.sql_query:
        return _finalize(
            ChatResponse(
                reply=action.direct_answer,
                intent=CopilotIntentType.ANSWER_QUESTION,
                dashboard=dash,
            ),
            cacheable=True,
        )

    if action.sql_query:
        try:
            safe_sql = validate_generated_sql_output(action.sql_query, dialect)
            _, rows = await _run_select(
                safe_sql or action.sql_query,
                engine=engine,
                dialect=dialect,
                target_schema=target_schema,
            )
            ans, _ = await model_gateway.invoke_with_resilience(
                lambda client: client.ainvoke(
                    [
                        SystemMessage(
                            content="Answer the user's question concisely in plain text using ONLY the query result rows below."
                        ),
                        HumanMessage(
                            content=f"QUESTION: {clean_message}\nSQL: {safe_sql}\nROWS: {json.dumps(rows[:25])}"
                        ),
                    ]
                ),
                tier="light",
            )
            return _finalize(
                ChatResponse(
                    reply=_extract_llm_text(ans.content),
                    intent=CopilotIntentType.ANSWER_QUESTION,
                    dashboard=dash,
                    sql_used=safe_sql,
                    rows_preview=rows[:10],
                ),
                cacheable=True,
            )
        except Exception as exc:
            return _finalize(
                ChatResponse(
                    reply=f"I tried running a query but hit a validation/execution error: {exc}",
                    intent=CopilotIntentType.ANSWER_QUESTION,
                    dashboard=dash,
                    sql_used=action.sql_query,
                )
            )

    return _finalize(
        ChatResponse(
            reply=action.reasoning or "How can I help with your data or dashboard?",
            intent=action.intent,
            dashboard=dash,
        )
    )
