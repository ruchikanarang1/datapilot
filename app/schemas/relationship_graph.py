from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class RelationshipCardinality(str, Enum):
    ONE_TO_ONE = "one_to_one"
    ONE_TO_MANY = "one_to_many"
    MANY_TO_ONE = "many_to_one"
    MANY_TO_MANY = "many_to_many"
    UNKNOWN = "unknown"


class RelationshipType(str, Enum):
    FOREIGN_KEY = "foreign_key"
    MASTER_DETAIL = "master_detail"
    BRIDGE_LINK = "bridge_link"
    SHARED_ENTITY = "shared_entity"
    SPECULATIVE = "speculative"


class ValidationStatusGraph(str, Enum):
    VALIDATED = "validated"
    SPECULATIVE = "speculative"
    CONFLICTING = "conflicting"
    UNSAFE_FOR_JOIN = "unsafe_for_join"


class ResolvedKeySpec(BaseModel):
    """2.2.1: Resolved row identifier (single, composite, or surrogate-required) for one table."""

    sheet_id: str
    primary_key_columns: list[str] = Field(default_factory=list)
    is_composite: bool = False
    is_surrogate_needed: bool = False
    uniqueness_verified: bool = False
    null_free: bool = False
    supporting_evidence: list[str] = Field(default_factory=list)
    contradicting_evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)


class ForeignKeyCandidate(BaseModel):
    """2.2.2 & 2.2.3: Foreign-key and cardinality inference between two tables."""

    source_sheet: str
    source_columns: list[str]
    target_sheet: str
    target_columns: list[str]
    cardinality: RelationshipCardinality
    value_overlap_ratio: float = Field(..., ge=0.0, le=1.0)
    reverse_overlap_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    type_compatible: bool = True
    target_is_unique: bool = False
    source_null_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    target_null_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    referential_integrity_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    orphan_count: int = 0
    null_component_rows: int = 0
    semantic_alignment: Literal["aligned", "weak", "conflicting"] = "aligned"
    evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    is_speculative: bool = False


class EntityMatchCandidate(BaseModel):
    """2.2.4: Cross-table entity resolution candidate (never auto-merged when uncertain)."""

    entity_domain: str
    source_sheet: str
    source_record_key: str
    source_display_label: str
    target_sheet: str
    target_record_key: str
    target_display_label: str
    match_kind: Literal["exact_key_match", "fuzzy_attribute_match", "conflicting_duplicate"]
    matching_signals: list[str] = Field(default_factory=list)
    conflicting_attributes: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    auto_merged: bool = False
    requires_human_review: bool = True


class BridgeTableSpec(BaseModel):
    """2.2.5: Detected bridge/junction table connecting two or more entity tables."""

    sheet_id: str
    sheet_name: str
    connected_sheets: list[str]
    foreign_key_columns: list[str]
    composite_key_columns: list[str] = Field(default_factory=list)
    double_counting_warning: str
    confidence: float = Field(..., ge=0.0, le=1.0)


class GraphTableNode(BaseModel):
    """2.2.6: Canonical node representing one table/entity in the relationship graph."""

    sheet_id: str
    sheet_name: str
    business_domain: str
    business_purpose: str
    table_kind: str
    grain_description: str
    resolved_key: ResolvedKeySpec
    is_bridge_table: bool = False
    aggregation_warning: str | None = None


class GraphRelationshipEdge(BaseModel):
    """2.2.6: Canonical edge connecting two tables with cardinality, validation, and safety."""

    edge_id: str
    source_sheet: str
    source_columns: list[str]
    target_sheet: str
    target_columns: list[str]
    relationship_type: RelationshipType
    cardinality: RelationshipCardinality
    evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    validation_status: ValidationStatusGraph
    safe_for_downstream: bool = True
    double_counting_risk: bool = False


class EntityResolutionCoverage(BaseModel):
    """Explicit boundedness metadata for cross-table entity resolution."""

    rows_per_sheet_limit: int = 250
    max_matches_limit: int = 50
    sheets_truncated: list[str] = Field(default_factory=list)
    matches_truncated: bool = False


class CanonicalRelationshipGraph(BaseModel):
    """2.2.6: Versioned canonical relationship graph consumed by dashboards and NL analytics."""

    graph_version: str = "2.2"
    semantic_version: str = "2.1"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    nodes: list[GraphTableNode] = Field(default_factory=list)
    edges: list[GraphRelationshipEdge] = Field(default_factory=list)
    bridge_tables: list[BridgeTableSpec] = Field(default_factory=list)
    entity_matches: list[EntityMatchCandidate] = Field(default_factory=list)
    entity_resolution_coverage: EntityResolutionCoverage = Field(default_factory=EntityResolutionCoverage)
    double_counting_risks: list[str] = Field(default_factory=list)
