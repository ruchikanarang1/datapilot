from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.ingestion import ETLReport
from app.schemas.relationship_graph import ValidationStatusGraph
from app.services.ingestion.semantic_memory import build_pending_review_queue


class SemanticQualityReport(BaseModel):
    """Phase 2.6: Deterministic semantic quality, readiness verdict, and governance telemetry."""

    job_id: str
    tables_total: int = 0
    tables_resolved_grain: int = 0
    tables_unresolved_grain: int = 0
    columns_total: int = 0
    columns_safe_for_downstream: int = 0
    columns_ambiguous_or_unresolved: int = 0
    edges_validated: int = 0
    edges_speculative_or_blocked: int = 0
    bridge_tables_count: int = 0
    entity_matches_pending: int = 0
    business_rules_verified: int = 0
    business_rules_mismatched: int = 0
    pending_reviews_count: int = 0
    semantic_quality_score: float = Field(..., ge=0.0, le=1.0)
    readiness_verdict: Literal[
        "ready_for_analytics",
        "review_recommended",
        "blocked_insufficient_evidence",
    ]
    recommendations: list[str] = Field(default_factory=list)


def evaluate_etl_semantic_quality(report: ETLReport) -> SemanticQualityReport:
    """Compute a reproducible SemanticQualityReport & readiness verdict for an ETLReport."""
    sem = report.semantic_understanding
    graph = report.relationship_graph
    br = report.business_rules_and_metrics
    queue = build_pending_review_queue(report)

    t_total = len(sem.tables) if sem else 0
    t_unresolved = sum(1 for t in sem.tables if t.inference.unresolved) if sem else 0
    t_resolved = t_total - t_unresolved

    c_total = sum(len(t.columns) for t in sem.tables) if sem else 0
    c_safe = sum(1 for t in sem.tables for c in t.columns if c.inference.safe_for_downstream) if sem else 0
    c_ambig = c_total - c_safe

    e_val = sum(
        1 for e in graph.edges
        if e.validation_status == ValidationStatusGraph.VALIDATED and e.safe_for_downstream
    ) if graph else 0
    e_unsafe = (len(graph.edges) - e_val) if graph else 0
    bridges = len(graph.bridge_tables) if graph else 0
    ent_pending = sum(1 for m in graph.entity_matches if m.requires_human_review) if graph else 0

    r_ver = sum(1 for r in br.discovered_rules if r.validation_status == "verified") if br else 0
    r_mis = sum(1 for r in br.discovered_rules if r.validation_status == "partial_mismatch") if br else 0

    if t_total == 0 or c_total == 0:
        return SemanticQualityReport(
            job_id=report.job_id,
            pending_reviews_count=queue.pending_count,
            semantic_quality_score=0.0,
            readiness_verdict="blocked_insufficient_evidence",
            recommendations=["No semantic understanding available; run ingestion pipeline first."],
        )

    grain_ratio = t_resolved / t_total
    col_ratio = c_safe / c_total
    edge_ratio = (e_val / (e_val + e_unsafe)) if (e_val + e_unsafe) > 0 else 1.0
    rule_penalty = min(0.15, 0.05 * r_mis)
    score = round(max(0.0, min(1.0, 0.40 * grain_ratio + 0.40 * col_ratio + 0.20 * edge_ratio - rule_penalty)), 4)

    recs: list[str] = []
    if t_unresolved > 0:
        recs.append(f"Resolve {t_unresolved} table(s) with unresolved grain via /ingestion/jobs/{report.job_id}/reviews.")
    if e_unsafe > 0:
        recs.append(f"Review {e_unsafe} speculative/unsafe join edge(s) before enabling cross-table joins.")
    if ent_pending > 0:
        recs.append(f"Confirm or reject {ent_pending} entity match candidate(s).")
    if r_mis > 0:
        recs.append(f"Inspect {r_mis} partial-mismatch business rule(s) for reconciliation errors.")
    if bridges > 0:
        recs.append(f"Ensure dashboards/SQL pre-aggregate across {bridges} detected bridge table(s).")

    if t_resolved == 0 or score < 0.50:
        verdict: Literal["ready_for_analytics", "review_recommended", "blocked_insufficient_evidence"] = "blocked_insufficient_evidence"
    elif queue.pending_count > 0 or r_mis > 0 or score < 0.85:
        verdict = "review_recommended"
    else:
        verdict = "ready_for_analytics"

    return SemanticQualityReport(
        job_id=report.job_id,
        tables_total=t_total,
        tables_resolved_grain=t_resolved,
        tables_unresolved_grain=t_unresolved,
        columns_total=c_total,
        columns_safe_for_downstream=c_safe,
        columns_ambiguous_or_unresolved=c_ambig,
        edges_validated=e_val,
        edges_speculative_or_blocked=e_unsafe,
        bridge_tables_count=bridges,
        entity_matches_pending=ent_pending,
        business_rules_verified=r_ver,
        business_rules_mismatched=r_mis,
        pending_reviews_count=queue.pending_count,
        semantic_quality_score=score,
        readiness_verdict=verdict,
        recommendations=recs,
    )
