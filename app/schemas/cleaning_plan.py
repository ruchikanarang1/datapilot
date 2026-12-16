from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.ingestion import PIICategory


class SemanticRole(str, Enum):
    IDENTIFIER = "identifier"
    CURRENCY_CODE = "currency_code"
    MONETARY_AMOUNT = "monetary_amount"
    RATIO_OR_PERCENTAGE = "ratio_or_percentage"
    MEASUREMENT_WITH_UNIT = "measurement_with_unit"
    TEMPORAL_DATE = "temporal_date"
    TEMPORAL_PERIOD = "temporal_period"
    BOOLEAN = "boolean"
    CATEGORICAL = "categorical"
    NUMERIC_MEASURE = "numeric_measure"
    FREE_TEXT = "free_text"
    PII = "pii"
    UNKNOWN = "unknown"


class ContradictionSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    HIGH = "high"


class InvestigationRequestType(str, Enum):
    FETCH_DISTINCT_VALUES = "fetch_distinct_values"
    CHECK_COLUMN_OVERLAP = "check_column_overlap"
    CHECK_ARITHMETIC_RELATION = "check_arithmetic_relation"
    CHECK_DATE_ORDERING = "check_date_ordering"
    INSPECT_OUTLIERS = "inspect_outliers"


class CrossTableRuleType(str, Enum):
    FK_REFERENCE = "fk_reference"
    ARITHMETIC_INVARIANT = "arithmetic_invariant"
    TEMPORAL_ORDERING = "temporal_ordering"
    GRAIN_GUARD = "grain_guard"


class ValuePatternHit(BaseModel):
    """Measured frequency of a value-level pattern in non-null cells."""

    pattern_name: str
    match_count: int
    match_ratio: float = Field(..., ge=0.0, le=1.0)
    examples_redacted: list[str] = Field(default_factory=list)


class ContradictionFlag(BaseModel):
    """Explicit uncertainty or conflicting evidence observed in raw values."""

    code: str
    description: str
    severity: ContradictionSeverity = ContradictionSeverity.WARNING


class NumericDistributionEvidence(BaseModel):
    """Distribution, IQR outlier count, and locale format evidence."""

    min_value: float
    p25: float
    median: float
    p75: float
    max_value: float
    iqr_outlier_count: int = 0
    locale_dot_decimal_count: int = 0
    locale_comma_decimal_count: int = 0


class CompositeCandidateKey(BaseModel):
    """Multi-column combination that uniquely identifies all rows."""

    columns: list[str]
    distinct_tuples: int
    total_rows: int


class MeasuredFunctionalDependency(BaseModel):
    """Measured single or composite functional dependency with support, coverage, and exceptions."""

    determinant_columns: list[str]
    dependent_columns: list[str]
    support: int
    coverage: float = Field(..., ge=0.0, le=1.0)
    confidence: float = Field(..., ge=0.0, le=1.0)
    exception_count: int = 0


class ColumnEvidenceProfile(BaseModel):
    """Domain-agnostic statistical and value-pattern evidence for one raw column."""

    column_name: str
    raw_header: str
    total_rows: int
    non_null_count: int
    null_count: int
    null_pct: float
    distinct_count: int
    cardinality_ratio: float
    is_candidate_key: bool
    is_constant: bool
    physical_types_observed: dict[str, int] = Field(default_factory=dict)
    pattern_evidence: list[ValuePatternHit] = Field(default_factory=list)
    discovered_unit_tokens: list[str] = Field(default_factory=list)
    validated_iso_currencies: list[str] = Field(default_factory=list)
    top_values_redacted: list[tuple[str, int]] = Field(default_factory=list)
    numeric_distribution: NumericDistributionEvidence | None = None
    pii_category: PIICategory = PIICategory.NONE
    is_pii: bool = False
    cell_level_pii_redactions: int = 0
    contradictions: list[ContradictionFlag] = Field(default_factory=list)


class SearchCoverageMetadata(BaseModel):
    """Reports whether composite-key and FD searches were exhaustive or bounded."""

    composite_key_search_bounded: bool = False
    composite_key_columns_evaluated: int = 0
    composite_key_eligible_columns: int = 0
    fd_search_bounded: bool = False
    fd_composite_columns_evaluated: int = 0
    fd_eligible_columns: int = 0


class SheetEvidenceProfile(BaseModel):
    """Immutable raw-data evidence summary for one sheet."""

    sheet_id: str
    source_file: str
    sheet_name: str
    row_count: int
    column_count: int
    header_row_index: int
    footer_rows_stripped: int
    exact_duplicate_rows: int = 0
    columns: list[ColumnEvidenceProfile]
    candidate_keys: list[str] = Field(default_factory=list)
    composite_candidate_keys: list[CompositeCandidateKey] = Field(default_factory=list)
    functional_dependencies: list[MeasuredFunctionalDependency] = Field(default_factory=list)
    search_coverage: SearchCoverageMetadata = Field(default_factory=SearchCoverageMetadata)


class CrossSheetOverlapEvidence(BaseModel):
    """Measured value overlap between columns across different sheets with neutral evidence."""

    source_sheet: str
    source_column: str
    target_sheet: str
    target_column: str
    overlap_ratio: float = Field(..., ge=0.0, le=1.0)
    reverse_overlap_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    distinct_source: int = 0
    distinct_target: int = 0
    null_ratio_source: float = Field(default=0.0, ge=0.0, le=1.0)
    null_ratio_target: float = Field(default=0.0, ge=0.0, le=1.0)
    cardinality_ratio_source: float = Field(default=0.0, ge=0.0, le=1.0)
    cardinality_ratio_target: float = Field(default=0.0, ge=0.0, le=1.0)
    physical_type_compatible: bool = True
    source_is_unique: bool = False
    target_is_unique: bool = False
    evidence_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    relationship_signals: list[str] = Field(default_factory=list)
    likely_relationship_kind: str = "ambiguous_overlap"  # fk_candidate | shared_category | coincidental | ambiguous_overlap


class BatchEvidenceProfile(BaseModel):
    """Complete Zero-PII evidence payload passed to the AI Cleaning Planner."""

    profile_version: str = "2.0"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sheets: list[SheetEvidenceProfile]
    cross_sheet_overlaps: list[CrossSheetOverlapEvidence] = Field(default_factory=list)


class InvestigationRequest(BaseModel):
    """Structured request emitted by the AI Planner when initial evidence is ambiguous."""

    request_type: InvestigationRequestType
    sheet_id: str
    columns: list[str]
    reason: str


class ColumnCleaningDecision(BaseModel):
    """AI-selected cleaning decision for one column; allows explicit abstention without an operator."""

    sheet_id: str
    column_name: str
    semantic_role: SemanticRole
    inferred_meaning: str
    supporting_evidence: list[str] = Field(default_factory=list)
    confidence: float = Field(..., ge=0.0, le=1.0)
    selected_operator: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    validation_requirements: list[str] = Field(default_factory=list)
    abstain_or_review: bool = False
    review_reason: str | None = None


class TableCleaningDecision(BaseModel):
    """AI-selected table-level grain and entity-resolution policy."""

    sheet_id: str
    entity_name: str
    grain_description: str
    business_key_columns: list[str] = Field(default_factory=list)
    deduplication_policy: str = "remove_exact_flag_key_conflicts"


class CrossTableRule(BaseModel):
    """AI-selected cross-column or cross-sheet validation rule."""

    rule_type: CrossTableRuleType
    source_sheet: str
    source_columns: list[str]
    target_sheet: str | None = None
    target_columns: list[str] = Field(default_factory=list)
    expression_hint: str = ""
    confidence: float = Field(..., ge=0.0, le=1.0)


class CleaningPlan(BaseModel):
    """Versioned, validated cleaning plan generated by the AI Planner."""

    plan_version: str = "2.0"
    profile_version: str = "2.0"
    planner_model: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    investigation_iteration: int = 0
    evidence_references: list[str] = Field(default_factory=list)
    domain_summary: str
    column_decisions: list[ColumnCleaningDecision] = Field(default_factory=list)
    table_decisions: list[TableCleaningDecision] = Field(default_factory=list)
    cross_table_rules: list[CrossTableRule] = Field(default_factory=list)
    investigation_requests: list[InvestigationRequest] = Field(default_factory=list)
    validation_passed: bool = False
    validation_errors: list[str] = Field(default_factory=list)
