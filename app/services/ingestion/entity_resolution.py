from __future__ import annotations

from dataclasses import dataclass, field

import polars as pl


@dataclass
class DuplicateResolutionResult:
    dataframe: pl.DataFrame
    exact_duplicates_removed: int = 0
    conflicting_business_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def resolve_duplicates(
    df: pl.DataFrame,
    *,
    business_key: str | None = None,
) -> DuplicateResolutionResult:
    """Separate exact row duplicates (removed) from conflicting business-key duplicates (retained & flagged)."""
    before = df.height
    deduped = df.unique(maintain_order=True)
    exact_removed = before - deduped.height

    conflicts: list[str] = []
    warnings: list[str] = []

    if business_key and business_key in deduped.columns:
        non_null = deduped.filter(pl.col(business_key).is_not_null())
        counts = non_null.group_by(business_key).len().filter(pl.col("len") > 1)
        if counts.height > 0:
            conflicts = [str(v) for v in counts[business_key].to_list()]
            warnings.append(
                f"Conflicting business-key duplicates detected on '{business_key}' "
                f"(retained for review): {', '.join(conflicts[:10])}"
            )

    return DuplicateResolutionResult(
        dataframe=deduped,
        exact_duplicates_removed=exact_removed,
        conflicting_business_keys=conflicts,
        warnings=warnings,
    )
