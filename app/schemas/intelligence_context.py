from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.business_rules import BatchBusinessRulesAndMetrics
from app.schemas.relationship_graph import CanonicalRelationshipGraph
from app.schemas.semantic_understanding import BatchSemanticUnderstanding


class DecisionOrigin(str, Enum):
    LLM = "llm"
    DETERMINISTIC_RULE = "deterministic_rule"
    USER_CORRECTION = "user_correction"
    FALLBACK = "fallback"


class StageGateResult(BaseModel):
    stage: str
    passed: bool
    warnings: list[str] = Field(default_factory=list)
    blocked_reasons: list[str] = Field(default_factory=list)
    checked_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class SharedIntelligenceContext(BaseModel):
    """Versioned, origin-tracked intelligence contract passed from Stage 2 to Stage 3+."""

    schema_version: str = "1.0"
    dataset_slug: str
    evidence_version: str = "1.0"
    semantic_understanding: BatchSemanticUnderstanding | None = None
    relationship_graph: CanonicalRelationshipGraph | None = None
    business_rules_and_metrics: BatchBusinessRulesAndMetrics | None = None

    # Validated, downstream-safe projections (never includes unvalidated inferences as facts)
    table_grains: dict[str, list[str]] = Field(default_factory=dict)
    table_kinds: dict[str, str] = Field(default_factory=dict)
    validated_edges: list[dict[str, Any]] = Field(default_factory=list)
    confirmed_metrics: list[dict[str, Any]] = Field(default_factory=list)
    unvalidated_tables: list[str] = Field(default_factory=list)
    decision_origins: dict[str, DecisionOrigin] = Field(default_factory=dict)
    gate_results: list[StageGateResult] = Field(default_factory=list)
