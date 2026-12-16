from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ValidationStatus(str, Enum):
    VALID = "valid"
    AUTO_NORMALIZED = "auto_normalized"
    RECONCILED = "reconciled"
    WARNING = "warning"
    INVALID = "invalid"
    REQUIRES_REVIEW = "requires_review"


class TransformationRecord(BaseModel):
    """Immutable provenance record for every standardization or validation event."""

    sheet_name: str
    column_name: str
    row_index: int
    original_value: Any
    standardized_value: Any
    rule_applied: str
    status: ValidationStatus
    confidence: float = 1.0
    requires_review: bool = False
    note: str = ""
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ProvenanceLog:
    """Bounded collector for cell- and row-level cleaning provenance."""

    def __init__(self, *, max_records: int = 5000) -> None:
        self.max_records = max_records
        self.records: list[TransformationRecord] = []
        self.counts_by_status: dict[str, int] = {s.value: 0 for s in ValidationStatus}

    def add(self, record: TransformationRecord) -> None:
        self.counts_by_status[record.status.value] = (
            self.counts_by_status.get(record.status.value, 0) + 1
        )
        if len(self.records) < self.max_records:
            self.records.append(record)

    def record(
        self,
        column: str,
        row_index: int | None,
        raw_value: Any,
        cleaned_value: Any,
        status: ValidationStatus,
        rule: str,
        *,
        sheet_name: str = "",
        confidence: float = 1.0,
    ) -> None:
        self.add(
            TransformationRecord(
                sheet_name=sheet_name,
                column_name=column,
                row_index=-1 if row_index is None else row_index,
                original_value=raw_value,
                standardized_value=cleaned_value,
                rule_applied=rule,
                status=status,
                confidence=confidence,
                requires_review=status in (ValidationStatus.REQUIRES_REVIEW, ValidationStatus.INVALID),
            )
        )

    def summary(self) -> dict[str, Any]:
        return {
            "total_transformations": sum(self.counts_by_status.values()),
            "recorded_samples": len(self.records),
            "counts_by_status": dict(self.counts_by_status),
        }
