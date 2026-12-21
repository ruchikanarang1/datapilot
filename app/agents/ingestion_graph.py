from __future__ import annotations

import json
import re
from typing import Any, TypedDict

import structlog
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from app.schemas.ingestion import (
    BatchClassificationResult,
    CriticVerdict,
    ForeignKeySpec,
    SchemaBlueprint,
    SheetProfile,
    TableRole,
    TargetColumnSpec,
    TargetTableSpec,
)
from app.services.llm import llm

logger = structlog.get_logger(__name__)

MAX_MODELING_ATTEMPTS = 3
CONFIDENCE_REVIEW_THRESHOLD = 0.75

_classifier_llm = llm.with_structured_output(BatchClassificationResult)
_architect_llm = llm.with_structured_output(SchemaBlueprint)
_critic_llm = llm.with_structured_output(CriticVerdict)


class IngestionState(TypedDict):
    dataset_slug: str
    sheet_profiles: list[dict[str, Any]]
    intelligence_context: dict[str, Any] | None
    classification: dict[str, Any] | None
    blueprint: dict[str, Any] | None
    critic_verdict: dict[str, Any] | None
    attempts: int
    error: str | None


async def sheet_classifier_node(state: IngestionState) -> dict[str, Any]:
    """Classify each sheet (fact/dimension/bridge/ignore), group for union, and tag columns."""
    system_prompt = """
    You are a Senior Data Engineer classifying cleaned Excel/CSV sheet profiles.
    You ONLY receive Zero-PII metadata profiles (never raw PII values).

    Your tasks:
    1. Summarize the business domain in 1-2 sentences.
    2. For each sheet_id:
       - Assign `group_name` (snake_case): sheets with the same entity/grain (e.g. Sales_Jan, Sales_Feb)
         MUST share the exact same `group_name` so they are unioned into one table.
       - Assign `role`: 'fact' (transactions/events/metrics), 'dimension' (entities/lookups),
         'bridge' (many-to-many), or 'ignore' (cover/notes/empty/pivot summary tabs).
       - Tag columns with clean `target_name` (snake_case), `business_description`,
         `semantic_role` ('key', 'measure', 'dimension_attr', 'timestamp', 'pii', 'drop'),
         and `is_required` (True for keys, core timestamps, and core measures).
    """

    intel = state.get("intelligence_context") or {}
    intel_summary = {
        "table_kinds": intel.get("table_kinds", {}),
        "table_grains": intel.get("table_grains", {}),
        "unvalidated_tables": intel.get("unvalidated_tables", []),
    }
    human_prompt = f"""
    DATASET SLUG: {state['dataset_slug']}

    UPSTREAM SEMANTIC INTELLIGENCE (authoritative for validated tables):
    {json.dumps(intel_summary, indent=2)}

    ZERO-PII SHEET PROFILES:
    {json.dumps(state['sheet_profiles'], indent=2)}
    """

    result = await _classifier_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    return {"classification": result.model_dump(), "error": None}


async def schema_architect_node(state: IngestionState) -> dict[str, Any]:
    """Design a normalized Star / 3NF PostgreSQL SchemaBlueprint from sheet classifications."""
    previous_verdict = state.get("critic_verdict") or {}
    previous_issues = previous_verdict.get("issues", [])

    system_prompt = """
    You are a Principal Data Architect designing a production PostgreSQL Star / 3NF schema
    for analytics and dashboards.

    RULES:
    1. Use snake_case table names prefixed with `dim_` for dimensions and `fact_` for facts
       (or `bridge_` for bridge tables).
    2. Every table MUST have a primary key. If no single natural column is 100% unique and non-null
       (`is_candidate_key == true`), set `use_surrogate_key: true` and include `id` (`BIGINT`) as PK.
    3. Use `functional_dependencies` from the profiles: if a wide flat `fact_` sheet contains
       repeating entity attributes (e.g., customer_id -> customer_name, country), extract a new
       `dim_` table by setting `extract_from_sheet_id` to that sheet_id and linking via ForeignKeySpec.
       Avoid over-normalizing single-column flags (like `status`).
    4. Every `source_column` in TargetColumnSpec MUST match an existing `column_name` in the source sheet(s).
    5. Dimension tables should appear BEFORE Fact tables in `tables` so FKs resolve cleanly.
    6. `indexes` MUST ONLY contain bare column names (e.g. `["order_date", "customer_id"]`),
       NEVER full `CREATE INDEX ...` SQL statements.
    7. If previous critic issues are provided, fix every single issue.
    """

    human_prompt = f"""
    DATASET SLUG: {state['dataset_slug']}

    SHEET PROFILES:
    {json.dumps(state['sheet_profiles'], indent=2)}

    CLASSIFICATION:
    {json.dumps(state['classification'], indent=2)}

    PREVIOUS CRITIC ISSUES TO FIX:
    {json.dumps(previous_issues)}
    """

    blueprint = await _architect_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    return {
        "blueprint": blueprint.model_dump(),
        "attempts": state.get("attempts", 0) + 1,
        "error": None,
    }


def validate_blueprint_deterministically(
    blueprint: SchemaBlueprint,
    profiles: list[SheetProfile],
) -> list[str]:
    """Run hard deterministic integrity checks on a SchemaBlueprint before LLM critic."""
    issues: list[str] = []
    profile_map = {p.sheet_id: p for p in profiles}

    if not blueprint.tables:
        return ["Blueprint contains zero tables."]

    table_names = [t.table_name for t in blueprint.tables]
    if len(table_names) != len(set(table_names)):
        issues.append("Duplicate table_name detected in blueprint.")

    table_map = {t.table_name: t for t in blueprint.tables}

    for table in blueprint.tables:
        if not re.match(r"^[a-z][a-z0-9_]{0,58}$", table.table_name):
            issues.append(f"Invalid SQL table name: '{table.table_name}'.")

        for sid in table.source_sheet_ids:
            if sid not in profile_map:
                issues.append(f"Table '{table.table_name}' references unknown sheet_id '{sid}'.")

        if table.extract_from_sheet_id and table.extract_from_sheet_id not in profile_map:
            issues.append(
                f"Table '{table.table_name}' extract_from_sheet_id '{table.extract_from_sheet_id}' not found."
            )

        if not table.primary_key and not table.use_surrogate_key:
            issues.append(f"Table '{table.table_name}' has no primary_key and use_surrogate_key is False.")

        # Verify natural PK is actually unique across source sheets when not using surrogate key
        if not table.use_surrogate_key and len(table.primary_key) == 1:
            pk_col = table.primary_key[0]
            for sid in table.source_sheet_ids:
                p = profile_map.get(sid)
                if p and pk_col not in p.candidate_keys and table.extract_from_sheet_id is None:
                    issues.append(
                        f"Table '{table.table_name}' uses '{pk_col}' as natural PK, "
                        f"but it is not a candidate key (unique + non-null) in '{sid}'. Set use_surrogate_key=True."
                    )

        # Verify FK targets exist
        for fk in table.foreign_keys:
            target = table_map.get(fk.references_table)
            if target is None:
                issues.append(
                    f"FK on '{table.table_name}.{fk.column}' references missing table '{fk.references_table}'."
                )
            else:
                target_cols = {c.name for c in target.columns}
                if target.use_surrogate_key:
                    target_cols.add("id")
                if fk.references_column not in target_cols:
                    issues.append(
                        f"FK on '{table.table_name}.{fk.column}' references missing column "
                        f"'{fk.references_table}.{fk.references_column}'."
                    )

        # Verify source_columns exist in at least one source sheet
        available_cols: set[str] = set()
        for sid in table.source_sheet_ids:
            if sid in profile_map:
                available_cols.update(c.column_name for c in profile_map[sid].columns)
        for col in table.columns:
            if col.source_column and available_cols and col.source_column not in available_cols:
                issues.append(
                    f"Column '{table.table_name}.{col.name}' maps to unknown source_column '{col.source_column}'."
                )

    return issues


async def modeling_critic_node(state: IngestionState) -> dict[str, Any]:
    """Validate the SchemaBlueprint with deterministic rules first, then LLM semantic critic."""
    profiles = [SheetProfile.model_validate(p) for p in state["sheet_profiles"]]
    blueprint = SchemaBlueprint.model_validate(state["blueprint"])

    det_issues = validate_blueprint_deterministically(blueprint, profiles)
    if det_issues:
        return {
            "critic_verdict": CriticVerdict(
                approved=False,
                confidence=0.3,
                issues=det_issues,
                requires_review=True,
            ).model_dump()
        }

    system_prompt = """
    You are a strict Data Architecture Critic reviewing a SchemaBlueprint.
    Check:
    1. Are fact vs dimension roles accurate?
    2. Are FKs and grain clear for BI dashboards?
    3. Are there any missing obvious relationships across sheets?
    Return approved=True if production-ready, else list concrete issues to fix.
    """
    human_prompt = f"""
    SHEET PROFILES:
    {json.dumps(state['sheet_profiles'], indent=2)}

    PROPOSED BLUEPRINT:
    {json.dumps(state['blueprint'], indent=2)}
    """

    verdict = await _critic_llm.ainvoke(
        [SystemMessage(content=system_prompt), HumanMessage(content=human_prompt)]
    )
    verdict.requires_review = verdict.confidence < CONFIDENCE_REVIEW_THRESHOLD
    return {"critic_verdict": verdict.model_dump()}


def route_after_critic(state: IngestionState) -> str:
    verdict = state.get("critic_verdict") or {}
    if verdict.get("approved"):
        return "approved"
    if state.get("attempts", 0) >= MAX_MODELING_ATTEMPTS:
        return "max_attempts"
    return "retry"


def build_ingestion_graph():
    workflow = StateGraph(IngestionState)
    workflow.add_node("sheet_classifier", sheet_classifier_node)
    workflow.add_node("schema_architect", schema_architect_node)
    workflow.add_node("modeling_critic", modeling_critic_node)

    workflow.add_edge(START, "sheet_classifier")
    workflow.add_edge("sheet_classifier", "schema_architect")
    workflow.add_edge("schema_architect", "modeling_critic")
    workflow.add_conditional_edges(
        "modeling_critic",
        route_after_critic,
        {
            "approved": END,
            "retry": "schema_architect",
            "max_attempts": END,
        },
    )
    return workflow.compile()


ingestion_graph = build_ingestion_graph()


def build_deterministic_fallback_blueprint(
    dataset_slug: str,
    profiles: list[SheetProfile],
) -> SchemaBlueprint:
    """Deterministic fallback blueprint when LLM is unavailable or fails."""
    tables: list[TargetTableSpec] = []
    for profile in profiles:
        safe_name = re.sub(r"[^a-z0-9]+", "_", profile.sheet_name.lower()).strip("_") or "table"
        cols = [
            TargetColumnSpec(
                name=c.column_name,
                sql_type=c.inferred_sql_type,
                nullable=c.null_count > 0,
                is_primary_key=False,
                source_column=c.column_name,
                description=f"Original header: {c.original_name}",
            )
            for c in profile.columns
            if c.null_pct < 0.99
        ]
        use_surrogate = len(profile.candidate_keys) == 0
        pk = ["id"] if use_surrogate else [profile.candidate_keys[0]]
        if not use_surrogate:
            for col in cols:
                if col.name == pk[0]:
                    col.is_primary_key = True
                    col.nullable = False

        tables.append(
            TargetTableSpec(
                table_name=f"tbl_{safe_name}"[:58],
                role=TableRole.FACT,
                source_sheet_ids=[profile.sheet_id],
                primary_key=pk,
                use_surrogate_key=use_surrogate,
                columns=cols,
                foreign_keys=[],
                indexes=[c.name for c in cols if c.sql_type in ("DATE", "TIMESTAMP")][:2],
            )
        )

    return SchemaBlueprint(
        dataset_slug=dataset_slug,
        domain_summary="Deterministic fallback schema generated from cleaned sheet profiles.",
        tables=tables,
        reasoning="Generated deterministically without LLM.",
    )
