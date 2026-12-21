from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from app.schemas.business_rules import BatchBusinessRulesAndMetrics
from app.schemas.cleaning_plan import BatchEvidenceProfile
from app.schemas.relationship_graph import CanonicalRelationshipGraph
from app.schemas.semantic_understanding import BatchSemanticUnderstanding


@runtime_checkable
class TabularSource(Protocol):
    """Source-agnostic protocol satisfied by ParsedSheet, CanonicalTable, and future adapters (Tally, BUSY, Sheets)."""

    sheet_id: str
    source_file: str
    sheet_name: str
    headers: list[str]
    rows: list[list[Any]]
    header_row_index: int
    footer_rows_stripped: int


class CanonicalTable(BaseModel):
    """Neutral tabular snapshot produced by any DataPilot source adapter (Excel, CSV, SQL, Tally, BUSY)."""

    sheet_id: str
    source_file: str
    sheet_name: str
    headers: list[str]
    rows: list[list[Any]]
    header_row_index: int = 0
    footer_rows_stripped: int = 0
    source_type: str = "file"
    declared_primary_key: list[str] = Field(default_factory=list)
    declared_foreign_keys: list[dict[str, Any]] = Field(default_factory=list)
    row_count_estimate: int | None = None


class ConnectionIntelligenceBundle(BaseModel):
    """Persisted Phases 2.1-2.5 semantic intelligence for an external SQL connection."""

    connection_id: str
    dialect: str
    target_schema: str
    workspace_id: str = "default"
    sampled_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sample_row_limit: int = 250
    tables_sampled: int = 0
    evidence: BatchEvidenceProfile
    semantic_understanding: BatchSemanticUnderstanding
    relationship_graph: CanonicalRelationshipGraph
    business_rules_and_metrics: BatchBusinessRulesAndMetrics
    warnings: list[str] = Field(default_factory=list)
