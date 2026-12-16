
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ForeignKeyProfile(BaseModel):
    constrained_columns: list[str]
    referred_schema: str | None = None
    referred_table: str
    referred_columns: list[str]


class IndexProfile(BaseModel):
    name: str | None = None
    columns: list[str]
    unique: bool = False


class ColumnStatistics(BaseModel):
    sample_size: int = 0
    null_count: int = 0
    null_rate: float | None = None
    distinct_count: int | None = None
    uniqueness_ratio: float | None = None
    minimum: str | None = None
    maximum: str | None = None
    statistics_are_sampled: bool = True


class ColumnProfile(BaseModel):
    name: str
    data_type: str
    nullable: bool
    primary_key: bool = False
    default: str | None = None

    sensitivity: Literal[
        "unknown",
        "likely_sensitive",
        "non_sensitive"
    ] = "unknown"

    profiling_status: Literal[
        "profiled",
        "skipped_sensitive",
        "unsupported_type",
        "not_sampled",
        "failed"
    ] = "not_sampled"

    statistics: ColumnStatistics | None = None


class TableProfile(BaseModel):
    schema_name: str
    name: str
    columns: list[ColumnProfile]
    primary_key: list[str] = Field(default_factory=list)
    foreign_keys: list[ForeignKeyProfile] = Field(default_factory=list)
    indexes: list[IndexProfile] = Field(default_factory=list)
    unique_constraints: list[list[str]] = Field(default_factory=list)
    sampling_method: str | None = None

    sample_size: int = 0
    profiling_status: Literal[
        "completed",
        "partial",
        "metadata_only",
        "failed"
    ] = "metadata_only"


class DatabaseProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str
    database_dialect: str
    database_version: str | None = None
    schemas: list[str]
    tables: list[TableProfile]

    created_at: datetime
    profiling_status: Literal[
        "completed",
        "partial",
        "failed"
    ]

    warnings: list[str] = Field(default_factory=list)

    total_tables: int
    total_columns: int

