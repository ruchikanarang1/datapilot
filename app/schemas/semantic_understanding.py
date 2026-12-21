from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class TableKind(str, Enum):
    TRANSACTIONAL = "transactional"
    MASTER_REFERENCE = "master_reference"
    EVENT_BASED = "event_based"
    AGGREGATE = "aggregate"
    SNAPSHOT = "snapshot"
    HISTORICAL = "historical"
    UNKNOWN = "unknown"


class BusinessRole(str, Enum):
    IDENTIFIER = "identifier"
    FOREIGN_KEY = "foreign_key"
    DIMENSION = "dimension"
    MEASURE = "measure"
    ATTRIBUTE = "attribute"
    TIMESTAMP = "timestamp"
    STATUS = "status"
    CATEGORY = "category"
    DERIVED_METRIC = "derived_metric"
    PII = "pii"
    UNKNOWN = "unknown"


class SemanticInterpretationMeta(BaseModel):
    """Evidence-backed provenance, calibrated confidence, and abstention state."""

    proposed_interpretation: str
    supporting_evidence: list[str] = Field(default_factory=list)
    contradicting_evidence: list[str] = Field(default_factory=list)
    raw_llm_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    calibrated_confidence: float = Field(..., ge=0.0, le=1.0)
    alternative_interpretations: list[str] = Field(default_factory=list)
    safe_for_downstream: bool = True
    unresolved: bool = False
    abstention_reason: str | None = None


class GrainHypothesis(BaseModel):
    """Explicit table-grain hypothesis backed by key and dependency evidence."""

    grain_description: str
    key_columns: list[str] = Field(default_factory=list)
    is_composite: bool = False
    supporting_evidence: list[str] = Field(default_factory=list)
    contradicting_evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)


class ColumnSemanticUnderstanding(BaseModel):
    """Semantic understanding of one column with calibrated confidence and ambiguity."""

    sheet_id: str
    column_name: str
    semantic_name: str
    description: str
    business_role: BusinessRole
    likely_data_type: str
    semantic_type: str
    unit: str | None = None
    currency: str | None = None
    is_nullable: bool = True
    is_business_critical: bool = False
    key_participation: Literal[
        "primary_candidate",
        "composite_key_part",
        "foreign_key_candidate",
        "none",
    ] = "none"
    is_ambiguous: bool = False
    inference: SemanticInterpretationMeta


class TableSemanticUnderstanding(BaseModel):
    """Semantic understanding of one ingested sheet/table."""

    sheet_id: str
    sheet_name: str
    business_purpose: str
    business_domain: str
    row_representation: str
    table_kind: TableKind
    contains_snapshots_or_history: bool = False
    primary_grain: GrainHypothesis
    alternative_grains: list[GrainHypothesis] = Field(default_factory=list)
    columns: list[ColumnSemanticUnderstanding] = Field(default_factory=list)
    inference: SemanticInterpretationMeta


class CrossTableSemanticLink(BaseModel):
    """Cross-table semantic relationship or conflict discovered from overlap evidence."""

    source_sheet: str
    source_column: str
    target_sheet: str
    target_column: str
    link_kind: Literal[
        "foreign_key_reference",
        "shared_entity",
        "shared_identifier",
        "master_detail",
        "conflicting_interpretation",
    ]
    description: str
    supporting_evidence: list[str] = Field(default_factory=list)
    contradicting_evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)


class SemanticProvenanceRecord(BaseModel):
    """Audit record for a semantic inference or abstention."""

    target: str
    decision_source: Literal["llm_calibrated", "evidence_calibrated", "abstained"]
    calibrated_confidence: float = Field(..., ge=0.0, le=1.0)
    unresolved: bool = False
    evidence_used: list[str] = Field(default_factory=list)
    contradictions_noted: list[str] = Field(default_factory=list)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BatchSemanticUnderstanding(BaseModel):
    """Versioned semantic understanding payload for a batch of ingested sheets."""

    semantic_version: str = "2.1"
    profile_version: str = "2.0"
    engine_mode: Literal["hybrid_llm_evidence", "deterministic_evidence"] = "deterministic_evidence"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    tables: list[TableSemanticUnderstanding] = Field(default_factory=list)
    cross_table_links: list[CrossTableSemanticLink] = Field(default_factory=list)
    provenance: list[SemanticProvenanceRecord] = Field(default_factory=list)
