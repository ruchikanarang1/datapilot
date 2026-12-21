from __future__ import annotations

from typing import Any

from app.schemas.business_rules import BatchBusinessRulesAndMetrics
from app.schemas.intelligence_context import (
    DecisionOrigin,
    SharedIntelligenceContext,
    StageGateResult,
)
from app.schemas.relationship_graph import CanonicalRelationshipGraph, ValidationStatusGraph
from app.schemas.semantic_understanding import BatchSemanticUnderstanding, TableKind


def _infer_table_origin(t_sem: Any, engine_mode: str) -> DecisionOrigin:
    ev = " ".join(t_sem.primary_grain.supporting_evidence + t_sem.inference.supporting_evidence).lower()
    if "human_confirmed" in ev:
        return DecisionOrigin.USER_CORRECTION
    if "fallback" in engine_mode.lower():
        return DecisionOrigin.FALLBACK
    if "llm" in engine_mode.lower():
        return DecisionOrigin.LLM
    return DecisionOrigin.DETERMINISTIC_RULE


def build_shared_intelligence_context(
    *,
    dataset_slug: str,
    semantic: BatchSemanticUnderstanding | None,
    graph: CanonicalRelationshipGraph | None,
    business_rules: BatchBusinessRulesAndMetrics | None,
    evidence_version: str = "1.0",
) -> SharedIntelligenceContext:
    """Build a versioned, validated SharedIntelligenceContext for downstream Stage 3+ consumers."""
    table_grains: dict[str, list[str]] = {}
    table_kinds: dict[str, str] = {}
    unvalidated_tables: list[str] = []
    decision_origins: dict[str, DecisionOrigin] = {}

    if semantic is not None:
        for t in semantic.tables:
            origin = _infer_table_origin(t, semantic.engine_mode)
            decision_origins[f"table:{t.sheet_name}"] = origin
            is_safe = (not t.inference.unresolved) and t.inference.safe_for_downstream
            if is_safe and t.primary_grain.key_columns:
                table_grains[t.sheet_name] = list(t.primary_grain.key_columns)
            else:
                unvalidated_tables.append(t.sheet_name)

            if t.table_kind == TableKind.MASTER_REFERENCE:
                table_kinds[t.sheet_name] = "dimension"
            elif t.table_kind == TableKind.TRANSACTIONAL:
                table_kinds[t.sheet_name] = "fact"
            else:
                table_kinds[t.sheet_name] = t.table_kind.value

    validated_edges: list[dict[str, Any]] = []
    if graph is not None:
        node_names = {n.sheet_id: n.sheet_name for n in graph.nodes}
        for n in graph.nodes:
            if n.is_bridge_table:
                table_kinds[n.sheet_name] = "bridge"
        for e in graph.edges:
            if e.safe_for_downstream and e.validation_status == ValidationStatusGraph.VALIDATED:
                validated_edges.append(
                    {
                        "source_table": node_names.get(e.source_sheet, e.source_sheet),
                        "source_columns": list(e.source_columns),
                        "target_table": node_names.get(e.target_sheet, e.target_sheet),
                        "target_columns": list(e.target_columns),
                        "cardinality": e.cardinality.value,
                        "confidence": e.confidence,
                    }
                )

    confirmed_metrics: list[dict[str, Any]] = []
    if business_rules is not None:
        for m in business_rules.metrics:
            confirmed_metrics.append(
                {
                    "sheet_id": m.sheet_id,
                    "column_name": m.column_name,
                    "additivity": m.additivity.value,
                    "valid_aggregations": list(m.valid_aggregations),
                    "formula": getattr(m, "derived_formula", None),
                    "is_uncertain": m.is_uncertain,
                }
            )

    ctx = SharedIntelligenceContext(
        dataset_slug=dataset_slug,
        evidence_version=evidence_version,
        semantic_understanding=semantic,
        relationship_graph=graph,
        business_rules_and_metrics=business_rules,
        table_grains=table_grains,
        table_kinds=table_kinds,
        validated_edges=validated_edges,
        confirmed_metrics=confirmed_metrics,
        unvalidated_tables=unvalidated_tables,
        decision_origins=decision_origins,
    )
    ctx.gate_results.append(validate_stage_gate("stage2_to_stage3", ctx))
    return ctx


def validate_stage_gate(stage: str, ctx: SharedIntelligenceContext) -> StageGateResult:
    """Validation gate between intelligence stages; flags unvalidated inferences."""
    warnings: list[str] = []
    if ctx.unvalidated_tables:
        warnings.append(
            f"Unvalidated/unresolved grain on table(s): {', '.join(ctx.unvalidated_tables)}. "
            "Downstream stages will not treat their grains as facts."
        )
    if ctx.relationship_graph is not None and not ctx.validated_edges and ctx.relationship_graph.edges:
        warnings.append("No relationship edges passed downstream safety validation.")
    return StageGateResult(stage=stage, passed=True, warnings=warnings)


def enforce_upstream_intelligence(blueprint: Any, ctx: SharedIntelligenceContext) -> Any:
    """Ensure SchemaBlueprint consumes upstream table_kinds and validated_edges."""
    from app.schemas.ingestion import ForeignKeySpec, TableRole

    table_by_source: dict[str, Any] = {}
    for tbl in blueprint.tables:
        for sid in tbl.source_sheet_ids:
            table_by_source[sid] = tbl
        matched_kind: str | None = None
        matched_grain: list[str] | None = None
        for sheet_name, kind in ctx.table_kinds.items():
            if tbl.table_name.endswith(sheet_name.lower()) or sheet_name.lower() in tbl.table_name.lower():
                matched_kind = kind
                table_by_source[sheet_name] = tbl
                matched_grain = ctx.table_grains.get(sheet_name)
                break
        if matched_kind == "dimension":
            tbl.role = TableRole.DIMENSION
        elif matched_kind == "bridge":
            tbl.role = TableRole.BRIDGE

        if matched_grain:
            col_names = {c.name for c in tbl.columns}
            if all(g in col_names for g in matched_grain):
                tbl.primary_key = list(matched_grain)
                tbl.use_surrogate_key = False

    for edge in ctx.validated_edges:
        src_cols = edge.get("source_columns") or []
        tgt_cols = edge.get("target_columns") or []
        if len(src_cols) != 1 or len(tgt_cols) != 1:
            continue
        src_tbl = table_by_source.get(edge.get("source_table", ""))
        tgt_tbl = table_by_source.get(edge.get("target_table", ""))
        if src_tbl is None or tgt_tbl is None or src_tbl.table_name == tgt_tbl.table_name:
            continue
        src_col, tgt_col = src_cols[0], tgt_cols[0]
        src_col_names = {c.name for c in src_tbl.columns}
        tgt_col_names = {c.name for c in tgt_tbl.columns}
        if src_col not in src_col_names or tgt_col not in tgt_col_names:
            continue
        already = any(
            fk.column == src_col and fk.references_table == tgt_tbl.table_name and fk.references_column == tgt_col
            for fk in src_tbl.foreign_keys
        )
        if not already:
            src_tbl.foreign_keys.append(
                ForeignKeySpec(
                    column=src_col,
                    references_table=tgt_tbl.table_name,
                    references_column=tgt_col,
                )
            )
    return blueprint


def validate_blueprint_before_load(blueprint: Any, ctx: SharedIntelligenceContext) -> StageGateResult:
    """Pre-load blueprint validation gate: verify PKs, FKs, and unvalidated-table safety."""
    table_cols = {t.table_name: {c.name for c in t.columns} for t in blueprint.tables}
    blocked: list[str] = []
    warnings: list[str] = []

    for t in blueprint.tables:
        cols = table_cols[t.table_name]
        if not t.use_surrogate_key:
            if not t.primary_key:
                blocked.append(f"Table '{t.table_name}' has no primary key and use_surrogate_key=False.")
            elif any(pk not in cols for pk in t.primary_key):
                blocked.append(f"Table '{t.table_name}' primary_key {t.primary_key} references missing columns.")
        for fk in t.foreign_keys:
            ref_cols = table_cols.get(fk.references_table)
            if ref_cols is None or fk.references_column not in ref_cols:
                blocked.append(
                    f"Table '{t.table_name}' FK '{fk.column}' references missing {fk.references_table}.{fk.references_column}."
                )

    for ut in ctx.unvalidated_tables:
        warnings.append(f"Table '{ut}' had unresolved grain; verify surrogate key or review queue before analytics.")

    return StageGateResult(
        stage="stage3_to_stage4_blueprint",
        passed=(len(blocked) == 0),
        warnings=warnings,
        blocked_reasons=blocked,
    )
