from __future__ import annotations

import json
from typing import Any, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.schemas.dashboard import ChartPlan, DashboardPlan, KPICardPlan
from app.services.llm import llm

_architect_llm = llm.with_structured_output(DashboardPlan)


class _RepairedQueryBatch(BaseModel):
    repaired_kpis: list[KPICardPlan] = Field(default_factory=list)
    repaired_charts: list[ChartPlan] = Field(default_factory=list)


class InterpretedInsights(BaseModel):
    executive_summary: str
    chart_insights: dict[str, str] = Field(
        default_factory=dict,
        description="Map of chart_id -> 1-sentence data-grounded insight.",
    )


_repair_llm = llm.with_structured_output(_RepairedQueryBatch)
_interpret_llm = llm.with_structured_output(InterpretedInsights)


class DashboardAgentState(TypedDict):
    mode: str  # "auto" | "custom" | "interpret"
    schema_context: str
    dialect: str
    target_schema: str
    user_prompt: str | None
    focus_topic: str | None
    plan: dict[str, Any] | None
    executed_results: dict[str, Any] | None
    interpreted: dict[str, Any] | None
    failed_queries: list[dict[str, str]]
    attempts: int


def _route_mode(state: DashboardAgentState) -> str:
    if state.get("failed_queries"):
        return "repair"
    if state.get("mode") == "interpret":
        return "interpret"
    return "custom" if state.get("mode") == "custom" else "auto"


async def auto_dashboard_architect_node(state: DashboardAgentState) -> dict[str, Any]:
    """Autonomously decide the best KPI cards and charts for the database schema."""
    system_prompt = f"""
    You are a Principal BI & Data Visualization Architect.
    Given a {state['dialect']} database schema (schema: `{state['target_schema']}`),
    design a state-of-the-art executive dashboard.

    RULES:
    1. Design 3 to 5 high-impact KPI cards (single-row, single-metric SELECT queries).
       Each KPI `sql_query` MUST return 1 row with `value_column` as a column alias.
    2. Design 4 to 6 diverse, insightful charts:
       - Use `line` or `area` for time trends (ORDER BY date/time ASC).
       - Use `bar` or `horizontal_bar` for top-N rankings (LIMIT 10 or 15).
       - Use `donut` for category share breakdowns (<= 7 categories).
       - Use `grouped_bar` or `stacked_bar` when comparing across a `series_column`.
       - Use `table` for detailed top-records drilldown.
    3. Every `sql_query` MUST be a valid {state['dialect']} SELECT query using ONLY
       tables/columns present in the schema. Qualify tables with `{state['target_schema']}.<table>`
       when target_schema is not `public` and not `main`.
    4. Set `col_span` to 6 (half width) or 12 (full width, e.g. wide time series or tables).
    5. Provide a sharp 2-3 sentence `executive_summary` explaining what the dashboard reveals.
    """

    human_prompt = f"""
    FOCUS TOPIC: {state.get('focus_topic') or 'Comprehensive Business Overview'}

    DATABASE SCHEMA:
    {state['schema_context']}
    """

    plan = await _architect_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    return {"plan": plan.model_dump(), "attempts": state.get("attempts", 0) + 1}


async def custom_chart_architect_node(state: DashboardAgentState) -> dict[str, Any]:
    """Design specific chart(s) or KPI(s) requested by the user in natural language."""
    system_prompt = f"""
    You are an expert BI Data Visualization Engineer.
    The user is asking for a specific chart or custom dashboard view on a {state['dialect']}
    database (schema: `{state['target_schema']}`).

    RULES:
    1. Build the exact chart(s) requested by the user, choosing the optimal `chart_type`
       (`line`, `area`, `bar`, `horizontal_bar`, `grouped_bar`, `stacked_bar`, `donut`, `pie`, `scatter`, `table`).
    2. If the user asks for specific colors in their prompt, include hex codes in `color_overrides`
       on the chart(s) if appropriate.
    3. Every `sql_query` MUST be a valid {state['dialect']} SELECT query using ONLY existing
       tables and columns. Qualify tables with `{state['target_schema']}.<table>` when
       target_schema is not `public` and not `main`.
    4. Include 0-2 supporting KPI cards only if helpful for the user's request.
    """

    human_prompt = f"""
    USER REQUEST:
    {state.get('user_prompt')}

    DATABASE SCHEMA:
    {state['schema_context']}
    """

    plan = await _architect_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    return {"plan": plan.model_dump(), "attempts": state.get("attempts", 0) + 1}


async def repair_queries_node(state: DashboardAgentState) -> dict[str, Any]:
    """Repair only the KPI/chart SQL queries that failed validation or execution."""
    system_prompt = f"""
    You are a SQL Debugger for {state['dialect']}.
    Fix ONLY the broken `sql_query` fields listed below while keeping IDs, titles,
    and column mappings consistent with the schema.
    """
    human_prompt = f"""
    DATABASE SCHEMA:
    {state['schema_context']}

    FAILED QUERIES:
    {json.dumps(state['failed_queries'], indent=2)}
    """

    repaired = await _repair_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    plan = DashboardPlan.model_validate(state["plan"])

    kpi_fixes = {k.kpi_id: k for k in repaired.repaired_kpis}
    chart_fixes = {c.chart_id: c for c in repaired.repaired_charts}

    plan.kpis = [kpi_fixes.get(k.kpi_id, k) for k in plan.kpis]
    plan.charts = [chart_fixes.get(c.chart_id, c) for c in plan.charts]

    return {
        "plan": plan.model_dump(),
        "failed_queries": [],
        "attempts": state.get("attempts", 0) + 1,
    }


async def interpret_results_node(state: DashboardAgentState) -> dict[str, Any]:
    """Synthesize executive_summary and per-chart insight_notes AFTER SQL execution."""
    system_prompt = """
    You are a Principal BI Analyst interpreting ACTUAL executed query results.
    RULES:
    1. Cite ONLY numbers, trends, and categories present in `executed_results`.
    2. Never invent numbers or trends not shown in the data.
    3. Write a crisp 2-3 sentence `executive_summary` and 1-sentence `chart_insights` per chart_id.
    """
    human_prompt = f"""
    EXECUTED KPI & CHART RESULTS:
    {json.dumps(state.get('executed_results') or {}, indent=2)}
    """
    interpreted = await _interpret_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    return {"interpreted": interpreted.model_dump()}


def build_dashboard_graph():
    workflow = StateGraph(DashboardAgentState)
    workflow.add_node("auto_architect", auto_dashboard_architect_node)
    workflow.add_node("custom_architect", custom_chart_architect_node)
    workflow.add_node("repair_queries", repair_queries_node)
    workflow.add_node("interpret_results", interpret_results_node)

    workflow.add_conditional_edges(
        START,
        _route_mode,
        {
            "auto": "auto_architect",
            "custom": "custom_architect",
            "repair": "repair_queries",
            "interpret": "interpret_results",
        },
    )
    workflow.add_edge("auto_architect", END)
    workflow.add_edge("custom_architect", END)
    workflow.add_edge("repair_queries", END)
    workflow.add_edge("interpret_results", END)
    return workflow.compile()


dashboard_graph = build_dashboard_graph()
