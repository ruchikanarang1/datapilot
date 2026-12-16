from __future__ import annotations

import re
from typing import Any

from app.services.ingestion.operators.provenance import ValidationStatus

_MEASUREMENT_RE = re.compile(
    r"^\s*([-+]?\d+(?:\.\d+)?)\s*([a-zA-Z]+)?\s*$"
)

# Conversion factors to canonical weight unit 'kg'
_WEIGHT_TO_KG: dict[str, float] = {
    "kg": 1.0,
    "kgs": 1.0,
    "kilogram": 1.0,
    "kilograms": 1.0,
    "g": 0.001,
    "gm": 0.001,
    "gms": 0.001,
    "gram": 0.001,
    "grams": 0.001,
    "lb": 0.45359237,
    "lbs": 0.45359237,
}


def parse_weight_measurement(
    raw_value: Any,
    separate_unit: Any = None,
) -> tuple[float | None, str | None, ValidationStatus, str]:
    """Extract numeric weight, resolve embedded vs. separate units, and convert to canonical kg."""
    if raw_value is None:
        return None, None, ValidationStatus.VALID, "null"

    raw_str = str(raw_value).strip()
    if not raw_str:
        return None, None, ValidationStatus.VALID, "empty"

    match = _MEASUREMENT_RE.match(raw_str)
    if not match:
        return None, None, ValidationStatus.INVALID, "unparseable_measurement"

    num = float(match.group(1))
    embedded_unit = match.group(2).lower() if match.group(2) else None
    sep_unit = str(separate_unit).strip().lower() if separate_unit is not None and str(separate_unit).strip() else None

    # Check conflict between embedded and separate unit
    if embedded_unit and sep_unit and _WEIGHT_TO_KG.get(embedded_unit) != _WEIGHT_TO_KG.get(sep_unit):
        return num, embedded_unit, ValidationStatus.REQUIRES_REVIEW, f"unit_conflict:{embedded_unit}_vs_{sep_unit}"

    unit = embedded_unit or sep_unit
    if unit is None:
        # Never assume missing unit is kg
        return num, None, ValidationStatus.WARNING, "missing_unit_retained"

    factor = _WEIGHT_TO_KG.get(unit)
    if factor is None:
        return num, unit, ValidationStatus.REQUIRES_REVIEW, f"unknown_unit:{unit}"

    canonical_kg = round(num * factor, 6)
    status = ValidationStatus.VALID if unit == "kg" and embedded_unit is None else ValidationStatus.AUTO_NORMALIZED
    return canonical_kg, "kg", status, f"converted_{unit}_to_kg"
