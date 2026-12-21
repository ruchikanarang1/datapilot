from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import polars as pl
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.cleaning_planner import run_cleaning_planner
from app.agents.ingestion_graph import (
    build_deterministic_fallback_blueprint,
    ingestion_graph,
)
from app.db.engine import analytics_engine, app_engine
from app.schemas.ingestion import (
    CriticVerdict,
    ETLJobStatus,
    ETLReport,
    PipelineEvent,
    SchemaBlueprint,
    SheetDiff,
    SheetProfile,
    TablePreview,
)
from app.services.ingestion.business_rule_engine import discover_business_rules_and_metrics
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet, parse_uploaded_file
from app.services.ingestion.normalizer import PreparedTable, prepare_tables
from app.services.ingestion.plan_executor import execute_cleaning_plan
from app.services.ingestion.relationship_intelligence import build_canonical_relationship_graph
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding
from app.services.ingestion.semantic_memory import apply_semantic_memory, semantic_memory_store
from app.services.ingestion.postgres_loader import load_prepared_tables
from app.services.profiling.policy import ProfilingPolicy
from app.services.profiling.profiler import profile_database
from app.services.relationships.engine import discover_relationships
from app.services.schema_inspector import inspect_database

logger = structlog.get_logger(__name__)


class IngestionJobStore:
    """In-memory job tracker for asynchronous ingestion runs."""

    def __init__(self) -> None:
        self._jobs: dict[str, ETLReport] = {}
        self._prepared_cache: dict[str, list[PreparedTable]] = {}
        self._stage2_cache: dict[str, tuple[dict[str, pl.DataFrame], list[SheetProfile]]] = {}

    def create(self, dataset_slug: str) -> ETLReport:
        job_id = f"job_{uuid4().hex[:12]}"
        safe_slug = re.sub(r"[^a-z0-9]+", "_", dataset_slug.lower()).strip("_") or "dataset"
        target_schema = f"ds_{safe_slug}_{job_id[-6:]}"[:58]
        report = ETLReport(
            job_id=job_id,
            status=ETLJobStatus.PENDING,
            dataset_slug=safe_slug,
            target_schema=target_schema,
            created_at=datetime.now(timezone.utc),
        )
        self._jobs[job_id] = report
        return report

    def get(self, job_id: str) -> ETLReport | None:
        return self._jobs.get(job_id)

    def list_jobs(self) -> list[ETLReport]:
        return list(self._jobs.values())

    def set_prepared(self, job_id: str, tables: list[PreparedTable]) -> None:
        self._prepared_cache[job_id] = tables

    def get_prepared(self, job_id: str) -> list[PreparedTable]:
        return self._prepared_cache.get(job_id, [])

    def set_stage2_checkpoint(
        self,
        job_id: str,
        dataframes: dict[str, pl.DataFrame],
        profiles: list[SheetProfile],
    ) -> None:
        self._stage2_cache[job_id] = (dataframes, profiles)
        try:
            ckpt_dir = Path("data/checkpoints") / job_id
            ckpt_dir.mkdir(parents=True, exist_ok=True)
            for sid, df in dataframes.items():
                df.write_parquet(ckpt_dir / f"{sid}.parquet")
            import json
            (ckpt_dir / "profiles.json").write_text(
                json.dumps([p.model_dump() for p in profiles]), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning("stage2_disk_checkpoint_skipped", job_id=job_id, error=str(exc))

    def get_stage2_checkpoint(
        self, job_id: str
    ) -> tuple[dict[str, pl.DataFrame], list[SheetProfile]] | None:
        if job_id in self._stage2_cache:
            return self._stage2_cache[job_id]
        ckpt_dir = Path("data/checkpoints") / job_id
        profiles_file = ckpt_dir / "profiles.json"
        if not profiles_file.exists():
            return None
        try:
            import json
            raw_profiles = json.loads(profiles_file.read_text(encoding="utf-8"))
            profiles = [SheetProfile.model_validate(p) for p in raw_profiles]
            dataframes = {
                p.sheet_id: pl.read_parquet(ckpt_dir / f"{p.sheet_id}.parquet")
                for p in profiles
                if (ckpt_dir / f"{p.sheet_id}.parquet").exists()
            }
            if dataframes:
                self._stage2_cache[job_id] = (dataframes, profiles)
                return dataframes, profiles
        except Exception as exc:
            logger.warning("stage2_disk_restore_failed", job_id=job_id, error=str(exc))
        return None

    async def persist(self, report: ETLReport, engine: AsyncEngine | None = None) -> None:
        """Persist ETLReport snapshot to app_engine so jobs survive server restarts."""
        target = engine or app_engine
        try:
            async with target.begin() as conn:
                await conn.execute(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS datapilot_ingestion_jobs (
                            job_id TEXT PRIMARY KEY,
                            status TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            report_json TEXT NOT NULL
                        )
                        """
                    )
                )
                existing = (
                    await conn.execute(
                        text("SELECT job_id FROM datapilot_ingestion_jobs WHERE job_id = :id"),
                        {"id": report.job_id},
                    )
                ).first()
                payload = {
                    "job_id": report.job_id,
                    "status": report.status.value,
                    "created_at": report.created_at.isoformat(),
                    "report_json": report.model_dump_json(),
                }
                if existing is None:
                    await conn.execute(
                        text(
                            """
                            INSERT INTO datapilot_ingestion_jobs (job_id, status, created_at, report_json)
                            VALUES (:job_id, :status, :created_at, :report_json)
                            """
                        ),
                        payload,
                    )
                else:
                    await conn.execute(
                        text(
                            """
                            UPDATE datapilot_ingestion_jobs
                            SET status = :status, report_json = :report_json
                            WHERE job_id = :job_id
                            """
                        ),
                        payload,
                    )
        except Exception as exc:
            logger.warning("job_persist_skipped", job_id=report.job_id, error=str(exc))

    async def load_persisted_jobs(self, engine: AsyncEngine | None = None) -> list[ETLReport]:
        """Load persisted jobs from app_engine and merge with any live in-memory jobs."""
        target = engine or app_engine
        try:
            async with target.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT report_json FROM datapilot_ingestion_jobs ORDER BY created_at DESC LIMIT 50"
                        )
                    )
                ).fetchall()
            for (raw_json,) in rows:
                rep = ETLReport.model_validate_json(raw_json)
                if rep.job_id not in self._jobs:
                    self._jobs[rep.job_id] = rep
        except Exception as exc:
            logger.debug("job_load_skipped", error=str(exc))
        return sorted(self._jobs.values(), key=lambda r: r.created_at, reverse=True)


job_store = IngestionJobStore()


def _emit(report: ETLReport, stage: str, message: str, **details) -> None:
    report.events.append(
        PipelineEvent(
            timestamp=datetime.now(timezone.utc),
            stage=stage,
            message=message,
            details=details,
        )
    )


def _json_safe_cell(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


async def run_ingestion_pipeline(
    job_id: str,
    files: list[tuple[str, bytes]],
    *,
    use_llm: bool = True,
    target_engine: AsyncEngine | None = None,
    pre_parsed_sheets: list[ParsedSheet] | None = None,
    fixed_target_schema: str | None = None,
) -> ETLReport:
    """Execute the full 5-stage pre-workflow ingestion pipeline."""
    report = job_store.get(job_id)
    if report is None:
        raise KeyError(f"Unknown job_id: {job_id}")
    if fixed_target_schema:
        report.target_schema = fixed_target_schema

    try:
        # Stage 1: Deterministic Structural Parsing
        report.status = ETLJobStatus.PARSING
        _emit(
            report,
            "parsing",
            f"Parsing {len(pre_parsed_sheets) if pre_parsed_sheets is not None else len(files)} source input(s)...",
        )
        await job_store.persist(report)
        parsed_sheets: list[ParsedSheet] = []
        if pre_parsed_sheets is not None:
            parsed_sheets.extend(pre_parsed_sheets)
            for s in pre_parsed_sheets:
                _emit(
                    report,
                    "parsing",
                    f"Loaded sheet '{s.sheet_name}' ({len(s.rows)} rows, {len(s.headers)} cols, header at row {s.header_row_index + 1}, {s.footer_rows_stripped} footer rows stripped)",
                    sheet=s.sheet_name,
                    rows=len(s.rows),
                    columns=s.headers,
                )
        else:
            for idx, (filename, content) in enumerate(files):
                sheets = parse_uploaded_file(content, filename, file_index=idx)
                parsed_sheets.extend(sheets)
                for s in sheets:
                    _emit(
                        report,
                        "parsing",
                        f"Detected sheet '{s.sheet_name}' ({len(s.rows)} rows, {len(s.headers)} cols, header at row {s.header_row_index + 1}, {s.footer_rows_stripped} footer rows stripped)",
                        sheet=s.sheet_name,
                        rows=len(s.rows),
                        columns=s.headers,
                    )

        if not parsed_sheets:
            raise ValueError("No non-empty tabular sheets were found in the uploaded files.")

        report.sheets_processed = len(parsed_sheets)

        # Stage 2: Evidence Profiling -> AI CleaningPlan -> OperatorRegistry Validated Execution
        report.status = ETLJobStatus.CLEANING
        _emit(report, "cleaning", "Building Zero-PII evidence profile and generating CleaningPlan...")
        evidence = build_batch_evidence_profile(parsed_sheets)
        _emit(
            report,
            "cleaning",
            f"Profiled {len(evidence.sheets)} sheet(s) and {len(evidence.cross_sheet_overlaps)} cross-sheet overlap(s).",
            cross_sheet_overlaps=len(evidence.cross_sheet_overlaps),
        )

        semantic_ctx = await build_batch_semantic_understanding(evidence, use_llm=use_llm)
        report.semantic_understanding = semantic_ctx
        unresolved_tables = [t.sheet_name for t in semantic_ctx.tables if t.inference.unresolved]
        _emit(
            report,
            "semantic_understanding",
            f"Inferred semantics for {len(semantic_ctx.tables)} table(s), {len(semantic_ctx.cross_table_links)} cross-table link(s) ({len(unresolved_tables)} unresolved grain).",
            semantic_version=semantic_ctx.semantic_version,
            engine_mode=semantic_ctx.engine_mode,
            unresolved_tables=unresolved_tables,
        )

        rel_graph = build_canonical_relationship_graph(evidence, semantic_ctx, sheets=parsed_sheets)
        memory = await semantic_memory_store.load(report.dataset_slug)
        apply_semantic_memory(memory, semantic_ctx, rel_graph, evidence=evidence)
        report.relationship_graph = rel_graph
        _emit(
            report,
            "relationship_graph",
            f"Built RelationshipGraph: {len(rel_graph.nodes)} node(s), {len(rel_graph.edges)} edge(s), {len(rel_graph.bridge_tables)} bridge table(s), {len(rel_graph.entity_matches)} entity match candidate(s).",
            graph_version=rel_graph.graph_version,
            bridge_tables=[b.sheet_name for b in rel_graph.bridge_tables],
            double_counting_risks=rel_graph.double_counting_risks,
        )

        br_metrics = discover_business_rules_and_metrics(parsed_sheets, evidence, semantic_ctx)
        apply_semantic_memory(memory, semantic_ctx, rel_graph, evidence=evidence, business_rules=br_metrics)
        report.business_rules_and_metrics = br_metrics
        report.warnings.extend(br_metrics.warnings)
        _emit(
            report,
            "business_rules",
            f"Discovered {len(br_metrics.discovered_rules)} business rule(s) and {len(br_metrics.metrics)} unified metric spec(s).",
            rules_count=len(br_metrics.discovered_rules),
            metrics_count=len(br_metrics.metrics),
        )

        plan = await run_cleaning_planner(
            evidence,
            parsed_sheets,
            semantic_context=semantic_ctx,
            relationship_graph=rel_graph,
            use_llm=use_llm,
        )
        report.cleaning_plan_summary = {
            "profile_version": plan.profile_version,
            "plan_version": plan.plan_version,
            "planner_model": plan.planner_model,
            "investigation_iteration": plan.investigation_iteration,
            "validation_passed": plan.validation_passed,
            "column_decisions": len(plan.column_decisions),
            "table_decisions": len(plan.table_decisions),
            "cross_table_rules": len(plan.cross_table_rules),
        }
        _emit(
            report,
            "cleaning",
            f"Validated CleaningPlan ({plan.planner_model}, {len(plan.column_decisions)} column decisions, {len(plan.cross_table_rules)} cross-table rules).",
        )

        raw_dfs, raw_profiles, col_types_by_sheet, provenance_by_sheet, post_warnings = (
            execute_cleaning_plan(parsed_sheets, evidence, plan)
        )
        sheet_by_id = {s.sheet_id: s for s in parsed_sheets}
        dataframes: dict[str, pl.DataFrame] = {}
        profiles: list[SheetProfile] = []
        diffs: list[SheetDiff] = []

        for profile in raw_profiles:
            sheet = sheet_by_id[profile.sheet_id]
            df = raw_dfs[profile.sheet_id]
            if df.height == 0:
                report.warnings.append(f"Skipped empty sheet '{sheet.sheet_name}' after cleaning.")
                continue
            dataframes[sheet.sheet_id] = df
            profiles.append(profile)
            report.warnings.extend(profile.warnings)

            diffs.append(
                SheetDiff(
                    sheet_name=sheet.sheet_name,
                    raw_headers=sheet.headers,
                    clean_columns=df.columns,
                    raw_sample_rows=[
                        [_json_safe_cell(v) for v in r] for r in sheet.rows[:8]
                    ],
                    cleaned_sample_rows=[
                        {k: _json_safe_cell(v) for k, v in row.items()}
                        for row in df.head(8).to_dicts()
                    ],
                    duplicate_rows_removed=profile.duplicate_rows_removed,
                    footer_rows_stripped=sheet.footer_rows_stripped,
                )
            )

            pii_cols = [c.column_name for c in profile.columns if c.is_pii]
            _emit(
                report,
                "cleaning",
                f"Cleaned '{sheet.sheet_name}': {profile.row_count} unique rows ({profile.duplicate_rows_removed} duplicates removed), {len(pii_cols)} PII column(s) masked, {len(profile.functional_dependencies)} entity dependency group(s) found",
                sheet=sheet.sheet_name,
                types=col_types_by_sheet.get(sheet.sheet_id, {}),
                pii_masked=pii_cols,
                candidate_keys=profile.candidate_keys,
                provenance=profile.provenance_summary,
            )

        for w in post_warnings:
            if w not in report.warnings:
                report.warnings.append(w)

        report.sheet_profiles = profiles
        report.sheet_diffs = diffs
        if not profiles:
            raise ValueError("All parsed sheets were empty after cleaning.")

        job_store.set_stage2_checkpoint(job_id, dataframes, profiles)
        try:
            import json
            ckpt_dir = Path("data/checkpoints") / job_id
            ckpt_dir.mkdir(parents=True, exist_ok=True)
            (ckpt_dir / "provenance.json").write_text(
                json.dumps(
                    {
                        sid: {
                            "summary": prov.summary(),
                            "records": [r.model_dump(mode="json") for r in prov.records],
                        }
                        for sid, prov in provenance_by_sheet.items()
                    }
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("provenance_persist_skipped", job_id=job_id, error=str(exc))
        return await _run_from_stage3(
            report,
            dataframes=dataframes,
            profiles=profiles,
            use_llm=use_llm,
            target_engine=target_engine,
        )

    except Exception as exc:
        logger.exception("ingestion_pipeline_failed", job_id=job_id)
        report.status = ETLJobStatus.FAILED
        report.error = str(exc)
        report.completed_at = datetime.now(timezone.utc)
        _emit(report, "failed", f"Pipeline failed: {exc}")
        await job_store.persist(report)
        return report


async def resume_ingestion_pipeline(
    job_id: str,
    *,
    use_llm: bool = True,
    target_engine: AsyncEngine | None = None,
) -> ETLReport:
    """Resume a PAUSED ingestion job from Stage 3 without re-parsing or re-cleaning."""
    report = job_store.get(job_id)
    if report is None:
        raise KeyError(f"Unknown job_id: {job_id}")

    checkpoint = job_store.get_stage2_checkpoint(job_id)
    if checkpoint is None:
        raise ValueError(
            "Stage 2 checkpoint is no longer in memory (server restarted). Please re-upload the file."
        )

    dataframes, profiles = checkpoint
    report.pause_reason = None
    report.error = None
    _emit(report, "modeling", f"Resuming job from Stage 3 (use_llm={use_llm})...")
    return await _run_from_stage3(
        report,
        dataframes=dataframes,
        profiles=profiles,
        use_llm=use_llm,
        target_engine=target_engine,
    )


async def _run_from_stage3(
    report: ETLReport,
    *,
    dataframes: dict[str, pl.DataFrame],
    profiles: list[SheetProfile],
    use_llm: bool,
    target_engine: AsyncEngine | None,
) -> ETLReport:
    job_id = report.job_id
    try:

        # Stage 3: LangGraph Semantic & Schema Modeling Agents (Metadata-Only, Zero-PII)
        report.status = ETLJobStatus.MODELING
        _emit(report, "modeling", "AI Schema Architect is classifying sheets and designing Star/3NF tables...")
        from app.services.ingestion.intelligence_gates import build_shared_intelligence_context

        intel_ctx = build_shared_intelligence_context(
            dataset_slug=report.dataset_slug,
            semantic=report.semantic_understanding,
            graph=report.relationship_graph,
            business_rules=report.business_rules_and_metrics,
        )
        for gate in intel_ctx.gate_results:
            for gw in gate.warnings:
                if gw not in report.warnings:
                    report.warnings.append(gw)

        blueprint: SchemaBlueprint | None = None
        critic_verdict: CriticVerdict | None = None

        if use_llm:
            try:
                graph_result = await ingestion_graph.ainvoke(
                    {
                        "dataset_slug": report.dataset_slug,
                        "sheet_profiles": [p.model_dump() for p in profiles],
                        "intelligence_context": intel_ctx.model_dump(mode="json"),
                        "classification": None,
                        "blueprint": None,
                        "critic_verdict": None,
                        "attempts": 0,
                        "error": None,
                    }
                )
                blueprint = SchemaBlueprint.model_validate(graph_result["blueprint"])
                if graph_result.get("critic_verdict"):
                    critic_verdict = CriticVerdict.model_validate(graph_result["critic_verdict"])
            except Exception as exc:
                err_str = str(exc)
                is_transient = any(
                    k in err_str.lower()
                    for k in ("503", "unavailable", "429", "resourceexhausted", "timeout", "overloaded")
                )
                if is_transient:
                    report.status = ETLJobStatus.PAUSED
                    report.pause_reason = err_str
                    _emit(
                        report,
                        "paused",
                        f"Paused at AI Modeling due to temporary LLM unavailability: {err_str}. Click Resume to retry.",
                    )
                    await job_store.persist(report)
                    return report
                logger.warning("llm_modeling_fallback", job_id=job_id, error=err_str)
                report.warnings.append(
                    f"AI modeling fell back to deterministic schema builder: {exc}"
                )

        if blueprint is None:
            blueprint = build_deterministic_fallback_blueprint(report.dataset_slug, profiles)
            critic_verdict = CriticVerdict(
                approved=True,
                confidence=0.85,
                issues=[],
                requires_review=False,
            )

        from app.services.ingestion.intelligence_gates import (
            enforce_upstream_intelligence,
            validate_blueprint_before_load,
        )

        blueprint = enforce_upstream_intelligence(blueprint, intel_ctx)
        bp_gate = validate_blueprint_before_load(blueprint, intel_ctx)
        if not bp_gate.passed:
            raise ValueError(f"Blueprint validation gate failed: {'; '.join(bp_gate.blocked_reasons)}")
        for gw in bp_gate.warnings:
            if gw not in report.warnings:
                report.warnings.append(gw)
        report.blueprint = blueprint
        report.critic_verdict = critic_verdict
        _emit(
            report,
            "modeling",
            f"Designed {len(blueprint.tables)} structured table(s): {', '.join(t.table_name for t in blueprint.tables)}",
            tables=[t.table_name for t in blueprint.tables],
            confidence=critic_verdict.confidence if critic_verdict else None,
        )

        # Stage 4: Deterministic Normalization & Bulk Load
        report.status = ETLJobStatus.LOADING
        _emit(report, "loading", f"Normalizing and bulk-loading into schema '{report.target_schema}'...")
        prepared = prepare_tables(blueprint, dataframes)
        if not prepared:
            raise ValueError("Normalization produced zero loadable tables.")

        job_store.set_prepared(job_id, prepared)
        report.table_previews = [
            TablePreview(
                table_name=item.spec.table_name,
                role=item.spec.role,
                columns=item.dataframe.columns,
                rows=[
                    {k: _json_safe_cell(v) for k, v in row.items()}
                    for row in item.dataframe.head(50).to_dicts()
                ],
                total_rows=item.dataframe.height,
            )
            for item in prepared
        ]

        summaries = await load_prepared_tables(
            report.target_schema,
            prepared,
            engine=target_engine,
        )
        report.tables_created = summaries
        report.total_rows_loaded = sum(s.rows_loaded for s in summaries)
        report.quarantined_rows = sum(s.quarantined_rows for s in summaries)
        _emit(
            report,
            "loading",
            f"Loaded {report.total_rows_loaded} rows across {len(summaries)} table(s) ({report.quarantined_rows} quarantined)",
        )

        # Stage 5: Post-Load Verification & Handoff to Existing Profiling + Relationship Engines
        report.status = ETLJobStatus.VERIFYING
        _emit(report, "verifying", "Profiling loaded tables and discovering relationships...")
        active_engine = target_engine or analytics_engine
        target_schemas = ["main"] if active_engine.dialect.name == "sqlite" else [report.target_schema]
        inspected = await inspect_database(engine=active_engine, allowed_schemas=target_schemas)

        db_profile = await profile_database(
            active_engine,
            ProfilingPolicy(schemas=tuple(target_schemas)),
        )
        rel_count = 0
        join_paths_summary = []
        try:
            rel_result = discover_relationships(db_profile)
            rel_count = len(rel_result.relationships)
            join_paths_summary = [
                {
                    "source": r.source_table,
                    "target": r.target_table,
                    "cardinality": r.cardinality.value,
                }
                for r in rel_result.relationships[:10]
            ]
        except Exception as rel_exc:
            logger.warning("relationship_discovery_skipped", error=str(rel_exc))

        report.profiling_summary = {
            "target_schema": report.target_schema,
            "verified_tables": sorted(inspected.keys()),
            "table_count": len(inspected),
            "relationships_discovered": rel_count,
            "join_paths": join_paths_summary,
        }

        report.status = ETLJobStatus.COMPLETED
        report.completed_at = datetime.now(timezone.utc)
        total_dupes = sum(p.duplicate_rows_removed for p in profiles)
        total_pii = sum(sum(1 for c in p.columns if c.is_pii) for p in profiles)
        total_fks = sum(len(t.foreign_keys) for t in blueprint.tables)
        report.human_report = [
            f"Parsed {report.sheets_processed} sheet(s) and automatically located header rows while stripping trailing totals.",
            f"Cleaned {report.total_rows_loaded} rows: removed {total_dupes} duplicate row(s), standardized dates/currencies/booleans, and masked {total_pii} PII column(s).",
            f"Created {len(summaries)} structured table(s) ({', '.join(s.table_name for s in summaries)}) in schema '{report.target_schema}' with {total_fks} foreign key relationship(s).",
        ]
        _emit(report, "completed", "Pipeline completed! Cleaned tables and datasheet are ready.")
        await job_store.persist(report)
        logger.info(
            "ingestion_pipeline_completed",
            job_id=job_id,
            target_schema=report.target_schema,
            tables=len(summaries),
            rows=report.total_rows_loaded,
        )
        return report

    except Exception as exc:
        logger.exception("ingestion_pipeline_failed", job_id=job_id)
        report.status = ETLJobStatus.FAILED
        report.error = str(exc)
        report.completed_at = datetime.now(timezone.utc)
        _emit(report, "failed", f"Pipeline failed: {exc}")
        await job_store.persist(report)
        return report
