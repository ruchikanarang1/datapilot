from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ReviewItemKind(str, Enum):
    UNRESOLVED_GRAIN = "unresolved_grain"
    SPECULATIVE_FK = "speculative_fk"
    ENTITY_MATCH = "entity_match"
    AMBIGUOUS_COLUMN = "ambiguous_column"
    CURRENCY_ALIAS = "currency_alias"


class ReviewResolutionAction(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"
    SET_VALUE = "set_value"


class PendingReviewItem(BaseModel):
    """One human-in-the-loop clarification item surfaced from Phases 2.1-2.3."""

    item_id: str
    kind: ReviewItemKind
    target: str
    summary: str
    options: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PendingReviewQueue(BaseModel):
    job_id: str
    dataset_slug: str
    pending_count: int = 0
    items: list[PendingReviewItem] = Field(default_factory=list)


class ReviewResolutionRequest(BaseModel):
    action: ReviewResolutionAction
    chosen_value: str | None = None
    note: str | None = None


class ConfirmedGrainEntry(BaseModel):
    columns: list[str]
    schema_fingerprint: str
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CurrencyAliasEntry(BaseModel):
    observed_symbol: str
    canonical_iso: str
    sheet_name: str | None = None
    column_name: str | None = None
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class EntityDecisionEntry(BaseModel):
    pair_key: str
    entity_domain: str
    source_sheet: str
    source_record_key: str
    source_label: str
    target_sheet: str
    target_record_key: str
    target_label: str
    canonical_label: str | None = None
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PersistenceStatus(BaseModel):
    persisted_to_db: bool = False
    persisted_to_disk: bool = False


class SemanticMemorySnapshot(BaseModel):
    """Tenant- and dataset-scoped semantic confirmations with schema fingerprints."""

    workspace_id: str = "default"
    dataset_slug: str
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    schema_fingerprints: dict[str, str] = Field(default_factory=dict)
    currency_aliases: dict[str, CurrencyAliasEntry] = Field(default_factory=dict)
    confirmed_grains: dict[str, ConfirmedGrainEntry] = Field(default_factory=dict)
    approved_fks: list[str] = Field(default_factory=list)
    rejected_fks: list[str] = Field(default_factory=list)
    approved_entity_pairs: dict[str, EntityDecisionEntry] = Field(default_factory=dict)
    rejected_entity_pairs: dict[str, EntityDecisionEntry] = Field(default_factory=dict)
    confirmed_column_roles: dict[str, str] = Field(default_factory=dict)
