from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import sqlglot
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlglot import exp

from app.agents.dashboard_graph import dashboard_graph
from app.db.engine import analytics_engine, analytics_reader_engine, app_engine
from app.schemas.dashboard import (
    AutoDashboardRequest,
    ChartPlan,
    ChartSpec,
    ChartType,
    CustomChartRequest,
    DashboardPlan,
    DashboardSpec,
    KPICardPlan,
    KPICardSpec,
    NumberFormat,
    SemanticModel,
    ThemeConfig,
)
from app.services.connections import connection_registry
from app.services.dashboard.analytical_discovery import run_analytical_discovery
from app.services.dashboard.chart_builder import (
    build_echarts_option,
    format_kpi_value,
    sanitize_rows,
)
from app.services.dashboard.semantic_model import build_semantic_model
from app.services.dashboard.theme_engine import resolve_theme_from_text
from app.services.dashboard.validator import (
    apply_chart_suitability_rules,
    validate_dashboard_analytically,
)
from app.services.profiling.policy import ProfilingPolicy
from app.services.profiling.profiler import profile_database
from app.services.profiling.sensitivity import is_likely_sensitive
from app.services.relationships.engine import discover_relationships
from app.services.schema_context import build_schema_context
from app.services.schema_inspector import inspect_database
from app.services.sql_validator import MAX_ROWS, SQLValidationError, validate_sql

logger = structlog.get_logger(__name__)

_MAX_REPAIR_PASSES = 2


class DashboardStore:
    """Dashboard store with durable PostgreSQL persistence in app_engine."""

    def __init__(self) -> None:
        self._dashboards: dict[str, DashboardSpec] = {}

    def save(self, dashboard: DashboardSpec) -> DashboardSpec:
        self._dashboards[dashboard.dashboard_id] = dashboard
        return dashboard

    def get(self, dashboard_id: str) -> DashboardSpec | None:
        return self._dashboards.get(dashboard_id)

    def list_all(self) -> list[DashboardSpec]:
        return sorted(self._dashboards.values(), key=lambda d: d.updated_at, reverse=True)

    async def persist(self, dashboard: DashboardSpec, engine: AsyncEngine | None = None) -> None:
        target = engine or app_engine
        try:
            async with target.begin() as conn:
                await conn.execute(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS datapilot_dashboards (
                            dashboard_id TEXT PRIMARY KEY,
                            updated_at TEXT NOT NULL,
                            spec_json TEXT NOT NULL
                        )
                        """
                    )
                )
                existing = (
                    await conn.execute(
                        text("SELECT dashboard_id FROM datapilot_dashboards WHERE dashboard_id = :id"),
                        {"id": dashboard.dashboard_id},
                    )
                ).first()
                payload = {
                    "dashboard_id": dashboard.dashboard_id,
                    "updated_at": dashboard.updated_at.isoformat(),
                    "spec_json": dashboard.model_dump_json(),
                }
                if existing is None:
                    await conn.execute(
                        text(
                            "INSERT INTO datapilot_dashboards (dashboard_id, updated_at, spec_json) "
                            "VALUES (:dashboard_id, :updated_at, :spec_json)"
                        ),
                        payload,
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE datapilot_dashboards SET updated_at = :updated_at, spec_json = :spec_json "
                            "WHERE dashboard_id = :dashboard_id"
                        ),
                        payload,
                    )
        except Exception as exc:
            logger.warning("dashboard_persist_skipped", dashboard_id=dashboard.dashboard_id, error=str(exc))

    async def load_persisted(self, engine: AsyncEngine | None = None) -> list[DashboardSpec]:
        target = engine or app_engine
        try:
            async with target.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT spec_json FROM datapilot_dashboards ORDER BY updated_at DESC LIMIT 50")
                    )
                ).fetchall()
            for (raw_json,) in rows:
                dash = DashboardSpec.model_validate_json(raw_json)
                if dash.dashboard_id not in self._dashboards:
                    self._dashboards[dash.dashboard_id] = dash
        except Exception as exc:
            logger.debug("dashboard_load_skipped", error=str(exc))
        return self.list_all()


dashboard_store = DashboardStore()


def _validate_read_only_sql(query: str, dialect: str) -> str:
    """Validate SELECT-only SQL using existing validate_sql for Postgres or sqlglot for other dialects."""
    if dialect == "postgres":
        return validate_sql(query)

    if not query or not query.strip():
        raise SQLValidationError("Empty SQL query")
    try:
        statements = sqlglot.parse(query, read=dialect)
    except sqlglot.errors.ParseError as exc:
        raise SQLValidationError(f"Invalid SQL syntax: {exc}") from exc

    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise SQLValidationError("Only single SELECT queries are permitted")

    return statements[0].sql(dialect=dialect)


async def _run_select(
    query: str,
    *,
    engine: AsyncEngine,
    dialect: str,
    target_schema: str | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    safe_sql = _validate_read_only_sql(query, dialect)
    async with engine.begin() as conn:
        if (
            target_schema
            and target_schema != "public"
            and engine.dialect.name == "postgresql"
            and target_schema.isidentifier()
        ):
            await conn.execute(text(f'SET LOCAL search_path TO "{target_schema}", public'))
        result = await conn.execute(text(safe_sql))
        rows = result.mappings().fetchmany(MAX_ROWS)
        columns = list(result.keys())
        return columns, sanitize_rows([dict(r) for r in rows])


async def _execute_plan(
    plan: DashboardPlan,
    *,
    engine: AsyncEngine,
    dialect: str,
    theme: ThemeConfig,
) -> tuple[list[KPICardSpec], list[ChartSpec], list[dict[str, str]]]:
    kpis: list[KPICardSpec] = []
    charts: list[ChartSpec] = []
    failed: list[dict[str, str]] = []

    for idx, kpi_plan in enumerate(plan.kpis):
        accent = kpi_plan.accent_color or theme.palette[idx % len(theme.palette)]
        try:
            _, rows = await _run_select(kpi_plan.sql_query, engine=engine, dialect=dialect)
            raw_val = rows[0].get(kpi_plan.value_column) if rows else None
            if raw_val is None and rows:
                # Fallback to first column if alias differed slightly
                raw_val = next(iter(rows[0].values()), None)
            kpis.append(
                KPICardSpec(
                    **kpi_plan.model_dump(exclude={"accent_color"}),
                    accent_color=accent,
                    value=raw_val,
                    formatted_value=format_kpi_value(
                        raw_val, kpi_plan.number_format, kpi_plan.currency_symbol
                    ),
                )
            )
        except Exception as exc:
            failed.append(
                {
                    "kind": "kpi",
                    "id": kpi_plan.kpi_id,
                    "sql_query": kpi_plan.sql_query,
                    "error": str(exc),
                }
            )
            kpis.append(
                KPICardSpec(
                    **kpi_plan.model_dump(exclude={"accent_color"}),
                    accent_color=accent,
                    error=str(exc),
                )
            )

    for chart_plan in plan.charts:
        try:
            cols, rows = await _run_select(chart_plan.sql_query, engine=engine, dialect=dialect)
            adapted_plan, _ = apply_chart_suitability_rules(chart_plan, rows)
            option = build_echarts_option(adapted_plan, rows, theme)
            charts.append(
                ChartSpec(
                    **adapted_plan.model_dump(),
                    columns=cols,
                    rows=rows,
                    row_count=len(rows),
                    echarts_option=option,
                )
            )
        except Exception as exc:
            failed.append(
                {
                    "kind": "chart",
                    "id": chart_plan.chart_id,
                    "sql_query": chart_plan.sql_query,
                    "error": str(exc),
                }
            )
            charts.append(
                ChartSpec(
                    **chart_plan.model_dump(),
                    error=str(exc),
                )
            )

    return kpis, charts, failed


def _resolve_target_engine(
    connection_id: str | None,
    engine_override: AsyncEngine | None,
    target_schema: str = "public",
) -> tuple[AsyncEngine, str]:
    if engine_override is not None:
        d = engine_override.dialect.name
        return engine_override, "postgres" if d == "postgresql" else d
    if connection_id:
        return (
            connection_registry.get_engine(connection_id),
            connection_registry.get_sqlglot_dialect(connection_id),
        )
    # Newly ingested ds_* schemas are created by analytics_engine
    if target_schema.startswith("ds_"):
        return analytics_engine, "postgres"
    return analytics_reader_engine, "postgres"


async def _load_schema_context(
    engine: AsyncEngine,
    target_schema: str,
    connection_id: str | None = None,
) -> str:
    """Build a rich, Zero-PII intelligence context using schema_inspector, profiler, and relationships."""
    allowed = ["main"] if engine.dialect.name == "sqlite" else [target_schema]
    schema = await inspect_database(engine=engine, allowed_schemas=allowed)
    if not schema:
        raise ValueError(f"No tables found in schema '{target_schema}'.")

    base_context = build_schema_context(schema)

    try:
        db_profile = await profile_database(
            engine,
            ProfilingPolicy(schemas=tuple(allowed)),
        )
        rel_result = discover_relationships(db_profile)

        lines = [base_context, "", "=== DATA INTELLIGENCE & PROFILING (ZERO-PII) ==="]
        for tbl in db_profile.tables:
            row_cnt = getattr(tbl, "row_count", getattr(tbl, "estimated_row_count", "?"))
            lines.append(
                f"\nTable `{tbl.name}` (rows: {row_cnt}, PK: {tbl.primary_key}):"
            )
            for col in tbl.columns:
                null_pct = getattr(col, "null_percentage", getattr(col, "null_pct", "?"))
                is_pii = getattr(col, "sensitive", getattr(col, "is_sensitive", False)) or is_likely_sensitive(col.name)
                if is_pii:
                    lines.append(
                        f"  - {col.name} ({col.data_type}): [PII REDACTED], null_pct={null_pct}%"
                    )
                    continue
                stats_parts = [f"null_pct={null_pct}%"]
                if getattr(col, "distinct_count", None) is not None:
                    stats_parts.append(f"distinct={col.distinct_count}")
                stats = getattr(col, "statistics", None)
                if stats and getattr(stats, "min_value", None) is not None:
                    stats_parts.append(
                        f"range=[{stats.min_value} .. {stats.max_value}]"
                    )
                samples = getattr(col, "sample_values", None)
                if samples:
                    stats_parts.append(f"samples={samples[:5]}")
                lines.append(f"  - {col.name} ({col.data_type}): {', '.join(stats_parts)}")

        if rel_result.relationships:
            lines.append("\n=== DISCOVERED RELATIONSHIPS & JOIN PATHS ===")
            for rel in rel_result.relationships:
                pairs = ", ".join(
                    f"{p.source_column}->{p.target_column}"
                    for p in getattr(rel, "column_pairs", [])
                )
                lines.append(
                    f"  - {rel.source_table} -> {rel.target_table} "
                    f"[{pairs}] ({rel.cardinality.value})"
                )

        # Phase 2.2 & 2.3: Canonical Relationship Graph + Unified Business Rules & Metrics
        intel_source = None
        try:
            from app.services.connections.intelligence import (
                analyze_connection_intelligence,
                connection_intelligence_store,
            )
            from app.services.ingestion.pipeline import job_store
            from app.services.ingestion.relationship_intelligence import (
                format_relationship_graph_for_analytics,
            )

            intel_source = next(
                (
                    j
                    for j in job_store.list_jobs()
                    if j.target_schema == target_schema
                    and (j.relationship_graph is not None or j.business_rules_and_metrics is not None)
                ),
                None,
            )
            if intel_source is None and connection_id:
                intel_source = await connection_intelligence_store.load(connection_id)
                if intel_source is None:
                    intel_source = await analyze_connection_intelligence(
                        connection_id,
                        engine_override=engine,
                        target_schema=target_schema,
                        use_llm=False,
                    )

            if intel_source is not None and intel_source.relationship_graph is not None:
                lines.append(format_relationship_graph_for_analytics(intel_source.relationship_graph))
            if intel_source is not None and intel_source.business_rules_and_metrics is not None:
                rules = intel_source.business_rules_and_metrics.discovered_rules
                if rules:
                    lines.append("\n=== DISCOVERED BUSINESS RULES & INVARIANTS ===")
                    for r in rules:
                        lines.append(
                            f"  - [{r.validation_status}] {r.sheet_name}: {r.expression} "
                            f"(matched {r.rows_matched}/{r.rows_evaluated})"
                        )
        except Exception as exc:
            logger.debug("schema_context_intelligence_skipped", error=str(exc))

        # Phase 2: Semantic Analytical Model
        pre_metrics = (
            intel_source.business_rules_and_metrics.metrics
            if (intel_source is not None and intel_source.business_rules_and_metrics is not None)
            else None
        )
        semantic_model = build_semantic_model(schema, precomputed_metrics=pre_metrics)
        if semantic_model.metrics:
            lines.append("\n=== SEMANTIC METRIC REGISTRY (ADDITIVITY RULES) ===")
            for m in semantic_model.metrics:
                flag = " [UNCERTAIN]" if m.is_uncertain else ""
                lines.append(
                    f"  - {m.source_table}.{m.source_columns[0]}: {m.additivity.value}, "
                    f"valid_aggs={m.valid_aggregations}, unit={m.unit or 'none'}{flag}"
                )

        # Phase 3: Pre-Planning Analytical Discovery
        discovery_text = await run_analytical_discovery(
            engine, target_schema, schema, semantic_model
        )
        lines.append("\n" + discovery_text)

        return "\n".join(lines)
    except Exception as exc:
        logger.warning("rich_profiling_context_fallback", error=str(exc))
        return base_context


async def _build_fallback_dashboard_plan(
    engine: AsyncEngine,
    target_schema: str,
) -> DashboardPlan:
    """Deterministic fallback dashboard when LLM is unavailable."""
    allowed = ["main"] if engine.dialect.name == "sqlite" else [target_schema]
    schema = await inspect_database(engine=engine, allowed_schemas=allowed)
    kpis: list[KPICardPlan] = []
    charts: list[ChartPlan] = []

    for idx, (tbl_name, info) in enumerate(list(schema.items())[:3]):
        qual = f"{target_schema}.{tbl_name}" if target_schema not in ("public", "main") and engine.dialect.name != "sqlite" else tbl_name
        kpis.append(
            KPICardPlan(
                kpi_id=f"kpi_rows_{idx}",
                title=f"Total {tbl_name.replace('_', ' ').title()}",
                subtitle=f"Rows in {tbl_name}",
                sql_query=f"SELECT COUNT(*) AS row_count FROM {qual}",
                value_column="row_count",
                number_format=NumberFormat.INTEGER,
            )
        )
        cols = [c["name"] for c in info.get("columns", [])]
        if cols:
            charts.append(
                ChartPlan(
                    chart_id=f"tbl_preview_{idx}",
                    title=f"{tbl_name.replace('_', ' ').title()} Preview",
                    subtitle=f"Top 25 rows from {tbl_name}",
                    chart_type=ChartType.TABLE,
                    sql_query=f"SELECT {', '.join(cols[:6])} FROM {qual} LIMIT 25",
                    x_column=cols[0],
                    y_columns=cols[1:2] or [cols[0]],
                    col_span=12,
                )
            )

    return DashboardPlan(
        title=f"{target_schema} Overview",
        description="Automated executive overview (deterministic fallback)",
        executive_summary=f"Showing live metrics and table previews across {len(schema)} table(s) in {target_schema}.",
        kpis=kpis,
        charts=charts,
    )


def _run_post_execution_critic(
    kpis: list[KPICardSpec],
    charts: list[ChartSpec],
) -> list[str]:
    """Deterministic post-execution analytical critic."""
    warnings: list[str] = []
    for k in kpis:
        if k.value is None and not k.error:
            warnings.append(f"KPI '{k.title}' returned NULL.")
    seen_titles: set[str] = set()
    for c in charts:
        if c.title in seen_titles:
            warnings.append(f"Duplicate chart title detected: '{c.title}'.")
        seen_titles.add(c.title)
        if c.row_count == 0 and not c.error:
            warnings.append(f"Chart '{c.title}' returned 0 rows.")
        if c.chart_type in (ChartType.PIE, ChartType.DONUT) and c.row_count > 12:
            warnings.append(
                f"Chart '{c.title}' is a {c.chart_type.value} with {c.row_count} categories (recommended <= 12)."
            )
    return warnings


async def create_auto_dashboard(
    request: AutoDashboardRequest,
    *,
    engine_override: AsyncEngine | None = None,
) -> DashboardSpec:
    """Mode 1: Autonomously design, execute, repair, and render a full BI dashboard."""
    engine, dialect = _resolve_target_engine(
        request.connection_id, engine_override, request.target_schema
    )
    schema_context = await _load_schema_context(
        engine, request.target_schema, connection_id=request.connection_id
    )
    theme = resolve_theme_from_text(request.style_prompt)

    try:
        state = await dashboard_graph.ainvoke(
            {
                "mode": "auto",
                "schema_context": schema_context,
                "dialect": dialect,
                "target_schema": request.target_schema,
                "user_prompt": None,
                "focus_topic": request.focus_topic,
                "plan": None,
                "failed_queries": [],
                "attempts": 0,
            }
        )
        plan = DashboardPlan.model_validate(state["plan"])
    except Exception as exc:
        logger.warning("auto_dashboard_llm_fallback", error=str(exc))
        plan = await _build_fallback_dashboard_plan(engine, request.target_schema)

    kpis, charts, failed = await _execute_plan(plan, engine=engine, dialect=dialect, theme=theme)
    for _ in range(_MAX_REPAIR_PASSES):
        if not failed:
            break
        repaired_state = await dashboard_graph.ainvoke(
            {
                "mode": "auto",
                "schema_context": schema_context,
                "dialect": dialect,
                "target_schema": request.target_schema,
                "user_prompt": None,
                "focus_topic": request.focus_topic,
                "plan": plan.model_dump(),
                "failed_queries": failed,
                "attempts": 1,
            }
        )
        plan = DashboardPlan.model_validate(repaired_state["plan"])
        kpis, charts, failed = await _execute_plan(plan, engine=engine, dialect=dialect, theme=theme)

    critic_warnings = _run_post_execution_critic(kpis, charts)
    validation_issues = validate_dashboard_analytically(kpis, charts)
    all_warnings = list(dict.fromkeys(critic_warnings + validation_issues))

    # Phase 4: Post-Execution Result Interpretation (never invent insights before SQL runs)
    exec_summary = plan.executive_summary
    try:
        interp_state = await dashboard_graph.ainvoke(
            {
                "mode": "interpret",
                "schema_context": schema_context,
                "dialect": dialect,
                "target_schema": request.target_schema,
                "user_prompt": None,
                "focus_topic": request.focus_topic,
                "plan": plan.model_dump(),
                "executed_results": {
                    "kpis": [
                        {"id": k.kpi_id, "title": k.title, "value": k.formatted_value}
                        for k in kpis
                    ],
                    "charts": [
                        {
                            "id": c.chart_id,
                            "title": c.title,
                            "row_count": c.row_count,
                            "sample_rows": c.rows[:10],
                        }
                        for c in charts
                    ],
                },
                "interpreted": None,
                "failed_queries": [],
                "attempts": 0,
            }
        )
        interp = interp_state.get("interpreted") or {}
        if interp.get("executive_summary"):
            exec_summary = interp["executive_summary"]
        chart_insights = interp.get("chart_insights") or {}
        for c in charts:
            if c.chart_id in chart_insights:
                c.insight_note = chart_insights[c.chart_id]
    except Exception as exc:
        logger.debug("post_execution_interpret_skipped", error=str(exc))

    now = datetime.now(timezone.utc)
    dashboard = DashboardSpec(
        dashboard_id=f"dash_{uuid4().hex[:12]}",
        title=plan.title,
        description=plan.description,
        executive_summary=exec_summary,
        mode="auto",
        connection_id=request.connection_id,
        target_schema=request.target_schema,
        theme=theme,
        kpis=kpis,
        charts=charts,
        created_at=now,
        updated_at=now,
        warnings=[f"Query failed: {f['id']} - {f['error']}" for f in failed] + all_warnings,
    )
    dashboard_store.save(dashboard)
    await dashboard_store.persist(dashboard)
    return dashboard


async def create_or_update_custom_dashboard(
    request: CustomChartRequest,
    *,
    engine_override: AsyncEngine | None = None,
) -> DashboardSpec:
    """Mode 2: Build a requested chart or style/update an existing dashboard via chat."""
    existing = dashboard_store.get(request.dashboard_id) if request.dashboard_id else None
    if request.dashboard_id and existing is None:
        await dashboard_store.load_persisted()
        existing = dashboard_store.get(request.dashboard_id)
    conn_id = request.connection_id or (existing.connection_id if existing else None)
    target_schema = existing.target_schema if existing else request.target_schema

    engine, dialect = _resolve_target_engine(conn_id, engine_override)
    schema_context = await _load_schema_context(engine, target_schema, connection_id=conn_id)

    style_hint = request.style_prompt or request.prompt
    theme = resolve_theme_from_text(style_hint, base=existing.theme if existing else None)

    state = await dashboard_graph.ainvoke(
        {
            "mode": "custom",
            "schema_context": schema_context,
            "dialect": dialect,
            "target_schema": target_schema,
            "user_prompt": request.prompt,
            "focus_topic": None,
            "plan": None,
            "failed_queries": [],
            "attempts": 0,
        }
    )
    plan = DashboardPlan.model_validate(state["plan"])
    new_kpis, new_charts, failed = await _execute_plan(plan, engine=engine, dialect=dialect, theme=theme)

    now = datetime.now(timezone.utc)
    if existing is not None:
        # Update theme on all existing charts + append newly requested charts/KPIs
        updated_charts = []
        for idx, c in enumerate(existing.charts):
            c_plan = ChartPlan(**c.model_dump(exclude={"columns", "rows", "row_count", "echarts_option", "error"}))
            c.echarts_option = build_echarts_option(c_plan, c.rows, theme)
            updated_charts.append(c)
        updated_charts.extend(new_charts)

        updated_kpis = []
        all_kpis = existing.kpis + new_kpis
        for idx, k in enumerate(all_kpis):
            k.accent_color = theme.palette[idx % len(theme.palette)]
            updated_kpis.append(k)

        existing.theme = theme
        existing.kpis = updated_kpis
        existing.charts = updated_charts
        existing.updated_at = now
        existing.warnings.extend(f"Query failed: {f['id']} - {f['error']}" for f in failed)
        dashboard_store.save(existing)
        await dashboard_store.persist(existing)
        return existing

    dashboard = DashboardSpec(
        dashboard_id=f"dash_{uuid4().hex[:12]}",
        title=plan.title,
        description=plan.description,
        executive_summary=plan.executive_summary,
        mode="custom",
        connection_id=conn_id,
        target_schema=target_schema,
        theme=theme,
        kpis=new_kpis,
        charts=new_charts,
        created_at=now,
        updated_at=now,
        warnings=[f"Query failed: {f['id']} - {f['error']}" for f in failed],
    )
    dashboard_store.save(dashboard)
    await dashboard_store.persist(dashboard)
    return dashboard


async def refresh_dashboards_for_schema(
    target_schema: str,
    *,
    engine_override: AsyncEngine | None = None,
) -> int:
    """Re-execute KPIs and charts for all persisted dashboards targeting `target_schema`."""
    await dashboard_store.load_persisted()
    matching = [d for d in dashboard_store.list_all() if d.target_schema == target_schema]
    refreshed = 0
    for dash in matching:
        try:
            engine, dialect = _resolve_target_engine(dash.connection_id, engine_override, target_schema)
            plan = DashboardPlan(
                title=dash.title,
                description=dash.description,
                executive_summary=dash.executive_summary,
                kpis=[
                    KPICardPlan(
                        kpi_id=k.kpi_id,
                        title=k.title,
                        subtitle=k.subtitle,
                        sql_query=k.sql_query,
                        value_column=k.value_column,
                        number_format=k.number_format,
                        unit=k.unit,
                    )
                    for k in dash.kpis
                ],
                charts=[
                    ChartPlan(
                        chart_id=c.chart_id,
                        title=c.title,
                        subtitle=c.subtitle,
                        chart_type=c.chart_type,
                        sql_query=c.sql_query,
                        x_column=c.x_column,
                        y_columns=c.y_columns,
                        series_column=c.series_column,
                        number_format=c.number_format,
                        col_span=c.col_span,
                    )
                    for c in dash.charts
                ],
            )
            kpis, charts, failed = await _execute_plan(plan, engine=engine, dialect=dialect, theme=dash.theme)
            dash.kpis = kpis
            dash.charts = charts
            dash.updated_at = datetime.now(timezone.utc)
            dash.warnings = [
                f"Schema or column mismatch after data sync on '{f['id']}': {f['error']}. "
                "If a column was renamed or removed in the source sheet, update or regenerate this dashboard."
                for f in failed
            ]
            dashboard_store.save(dash)
            await dashboard_store.persist(dash)
            refreshed += 1
        except Exception as exc:
            logger.warning("dashboard_refresh_failed", dashboard_id=dash.dashboard_id, error=str(exc))
    return refreshed
