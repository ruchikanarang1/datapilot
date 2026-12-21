from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from app.schemas.business_rules import BatchBusinessRulesAndMetrics
from app.schemas.relationship_graph import CanonicalRelationshipGraph
from app.schemas.semantic_understanding import BatchSemanticUnderstanding

from pydantic import BaseModel, Field


class PIICategory(str, Enum):
    NONE = "none"
    EMAIL = "email"
    PHONE = "phone"
    SSN = "ssn"
    CREDIT_CARD = "credit_card"
    IBAN = "iban"
    NAME = "name"
    ADDRESS = "address"
    DOB = "dob"
    SALARY = "salary"
    SECRET = "secret"
    IP_ADDRESS = "ip_address"


class TableRole(str, Enum):
    FACT = "fact"
    DIMENSION = "dimension"
    BRIDGE = "bridge"
    IGNORE = "ignore"


class SemanticRole(str, Enum):
    KEY = "key"
    MEASURE = "measure"
    DIMENSION_ATTR = "dimension_attr"
    TIMESTAMP = "timestamp"
    PII = "pii"
    DROP = "drop"


class ETLJobStatus(str, Enum):
    PENDING = "pending"
    PARSING = "parsing"
    CLEANING = "cleaning"
    MODELING = "modeling"
    PAUSED = "paused"
    LOADING = "loading"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"


class FunctionalDependency(BaseModel):
    """Detected deterministic dependency: determinant -> dependent columns."""

    determinant: str
    dependents: list[str]
    confidence: float


class RedactedColumnProfile(BaseModel):
    """Zero-PII column summary safe to send to LangGraph LLM agents."""

    column_name: str
    original_name: str
    inferred_sql_type: str
    total_count: int
    null_count: int
    null_pct: float
    distinct_count: int
    cardinality_ratio: float
    is_candidate_key: bool
    is_constant: bool
    pii_category: PIICategory = PIICategory.NONE
    is_pii: bool = False
    min_value: str | None = None
    max_value: str | None = None
    sample_values_redacted: list[str] = Field(default_factory=list)
    format_mask: str | None = None
    cleaning_notes: list[str] = Field(default_factory=list)


class SheetProfile(BaseModel):
    """Compact structural + statistical profile of one parsed & cleaned sheet."""

    sheet_id: str
    source_file: str
    sheet_name: str
    row_count: int
    column_count: int
    header_row_index: int
    duplicate_rows_removed: int = 0
    footer_rows_stripped: int = 0
    columns: list[RedactedColumnProfile]
    candidate_keys: list[str] = Field(default_factory=list)
    functional_dependencies: list[FunctionalDependency] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    provenance_summary: dict[str, Any] = Field(default_factory=dict)
    provenance_records: list[dict[str, Any]] = Field(default_factory=list)


class ColumnSemanticTag(BaseModel):
    column_name: str
    target_name: str
    business_description: str
    semantic_role: SemanticRole
    is_required: bool = False


class SheetClassification(BaseModel):
    sheet_id: str
    group_name: str = Field(
        ...,
        description="Logical table group; sheets with identical schema share group_name for vertical union.",
    )
    role: TableRole
    reasoning: str
    column_tags: list[ColumnSemanticTag] = Field(default_factory=list)


class BatchClassificationResult(BaseModel):
    domain_summary: str
    classifications: list[SheetClassification]


class ForeignKeySpec(BaseModel):
    column: str
    references_table: str
    references_column: str


class TargetColumnSpec(BaseModel):
    name: str
    sql_type: str
    nullable: bool = True
    is_primary_key: bool = False
    source_column: str | None = None
    description: str = ""


class TargetTableSpec(BaseModel):
    table_name: str
    role: TableRole
    source_sheet_ids: list[str]
    primary_key: list[str] = Field(default_factory=list)
    use_surrogate_key: bool = False
    columns: list[TargetColumnSpec]
    foreign_keys: list[ForeignKeySpec] = Field(default_factory=list)
    indexes: list[str] = Field(default_factory=list)
    extract_from_sheet_id: str | None = Field(
        default=None,
        description="Set when this dimension is normalized/extracted out of a wider flat fact sheet.",
    )


class SchemaBlueprint(BaseModel):
    dataset_slug: str
    domain_summary: str
    tables: list[TargetTableSpec]
    reasoning: str


class CriticVerdict(BaseModel):
    approved: bool
    confidence: float = Field(..., ge=0.0, le=1.0)
    issues: list[str] = Field(default_factory=list)
    requires_review: bool = False


class TableLoadSummary(BaseModel):
    table_name: str
    role: TableRole
    rows_loaded: int
    quarantined_rows: int = 0


class PipelineEvent(BaseModel):
    timestamp: datetime
    stage: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class TablePreview(BaseModel):
    table_name: str
    role: TableRole
    columns: list[str]
    rows: list[dict[str, Any]]
    total_rows: int


class SheetDiff(BaseModel):
    """Before vs. After cleaning comparison for a single sheet."""

    sheet_name: str
    raw_headers: list[str]
    clean_columns: list[str]
    raw_sample_rows: list[list[Any]] = Field(default_factory=list)
    cleaned_sample_rows: list[dict[str, Any]] = Field(default_factory=list)
    duplicate_rows_removed: int = 0
    footer_rows_stripped: int = 0


class ETLReport(BaseModel):
    job_id: str
    status: ETLJobStatus
    dataset_slug: str
    target_schema: str
    created_at: datetime
    completed_at: datetime | None = None
    sheets_processed: int = 0
    tables_created: list[TableLoadSummary] = Field(default_factory=list)
    total_rows_loaded: int = 0
    quarantined_rows: int = 0
    warnings: list[str] = Field(default_factory=list)
    events: list[PipelineEvent] = Field(default_factory=list)
    sheet_profiles: list[SheetProfile] = Field(default_factory=list)
    sheet_diffs: list[SheetDiff] = Field(default_factory=list)
    table_previews: list[TablePreview] = Field(default_factory=list)
    blueprint: SchemaBlueprint | None = None
    critic_verdict: CriticVerdict | None = None
    profiling_summary: dict[str, Any] | None = None
    semantic_understanding: BatchSemanticUnderstanding | None = None
    relationship_graph: CanonicalRelationshipGraph | None = None
    business_rules_and_metrics: BatchBusinessRulesAndMetrics | None = None
    cleaning_plan_summary: dict[str, Any] | None = None
    human_report: list[str] = Field(default_factory=list)
    pause_reason: str | None = None
    error: str | None = None
