from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class RuleCategory(str, Enum):
    ARITHMETIC_INVARIANT = "arithmetic_invariant"
    TEMPORAL_ORDERING = "temporal_ordering"
    SIGN_CONSTRAINT = "sign_constraint"
    RANGE_BOUND = "range_bound"


class AdditivityKind(str, Enum):
    ADDITIVE = "additive"
    SEMI_ADDITIVE = "semi_additive"
    NON_ADDITIVE = "non_additive"


class DiscoveredBusinessRule(BaseModel):
    """Evidence-verified cross-column arithmetic, temporal, or sign invariant."""

    rule_id: str
    sheet_id: str
    sheet_name: str
    rule_category: RuleCategory
    expression: str
    involved_columns: list[str]
    rows_evaluated: int = 0
    rows_matched: int = 0
    rows_violated: int = 0
    rows_missing_input: int = 0
    match_ratio: float = Field(..., ge=0.0, le=1.0)
    tolerance: float = 0.0
    violation_row_indices: list[int] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    validation_status: Literal["verified", "partial_mismatch", "failed_or_rejected"]


class UnifiedMetricSpec(BaseModel):
    """Evidence-backed metric additivity and valid aggregation specification."""

    sheet_id: str
    column_name: str
    semantic_name: str
    additivity: AdditivityKind
    valid_aggregations: list[str] = Field(default_factory=list)
    default_formula: str
    unit: str | None = None
    currency: str | None = None
    is_uncertain: bool = False
    uncertainty_reason: str | None = None
    evidence: list[str] = Field(default_factory=list)


class BatchBusinessRulesAndMetrics(BaseModel):
    """Versioned Phase 2.3 output: discovered business rules and unified metric semantics."""

    version: str = "2.3"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    discovered_rules: list[DiscoveredBusinessRule] = Field(default_factory=list)
    metrics: list[UnifiedMetricSpec] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
