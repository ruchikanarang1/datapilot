
from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class RelationshipSource(StrEnum):
    DECLARED_FOREIGN_KEY = "declared_foreign_key"
    INFERRED_SCHEMA = "inferred_schema"


class Cardinality(StrEnum):
    ONE_TO_ONE = "one_to_one"
    MANY_TO_ONE = "many_to_one"
    ONE_TO_MANY = "one_to_many"
    UNKNOWN = "unknown"


class RelationshipStatus(StrEnum):
    VERIFIED = "verified"
    REQUIRES_VALIDATION = "requires_validation"


class TableNode(BaseModel):
    model_config = ConfigDict(frozen=True)

    table_id: str
    schema_name: str
    table_name: str
    is_external: bool = False


class ColumnPair(BaseModel):
    model_config = ConfigDict(frozen=True)

    source_column: str
    target_column: str


class Relationship(BaseModel):
    model_config = ConfigDict(frozen=True)

    relationship_id: str
    source_table: str
    target_table: str
    column_pairs: list[ColumnPair]

    source: RelationshipSource
    status: RelationshipStatus

    cardinality: Cardinality
    reverse_cardinality: Cardinality

    source_columns_unique: bool | None = None
    target_columns_unique: bool | None = None
    nullable: bool | None = None

    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)


class InferredRelationshipCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    candidate_id: str
    source_table: str
    target_table: str
    column_pairs: list[ColumnPair]

    confidence: float = Field(ge=0.0, le=1.0)
    status: RelationshipStatus = RelationshipStatus.REQUIRES_VALIDATION
    evidence: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class JoinPath(BaseModel):
    source_table: str
    target_table: str
    relationship_ids: list[str]
    tables: list[str]
    hop_count: int


class JoinPathResult(BaseModel):
    source_table: str
    target_table: str
    shortest_paths: list[JoinPath] = Field(default_factory=list)
    ambiguous: bool = False
    truncated: bool = False


class GraphAnalysis(BaseModel):
    connected_components: list[list[str]]
    disconnected_tables: list[str]
    contains_cycles: bool
    cycle_edges: list[str] = Field(default_factory=list)


class RelationshipDiscoveryResult(BaseModel):
    profile_id: str
    nodes: list[TableNode]
    relationships: list[Relationship]
    inferred_candidates: list[InferredRelationshipCandidate]
    graph: GraphAnalysis
    warnings: list[str] = Field(default_factory=list)
