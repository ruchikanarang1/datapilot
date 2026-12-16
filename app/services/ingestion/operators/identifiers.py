from __future__ import annotations

import re
from typing import Any

from app.services.ingestion.operators.provenance import ValidationStatus

# Common business identifier patterns: e.g. C0113, ORD-00029, P-1008, RET-001
_PREFIX_NUM_RE = re.compile(r"^([a-zA-Z]{1,6})[\s_-]?(\d{2,10})$")


def normalize_identifier(
    value: Any,
    *,
    preferred_separator: str | None = None,
) -> tuple[str | None, ValidationStatus, str]:
    """Normalize an identifier while preserving leading zeros and unambiguous structure.

    Examples:
      'c0113'     -> ('C0113', AUTO_NORMALIZED)
      'ord-00029' -> ('ORD-00029', AUTO_NORMALIZED)
      'P1008'     -> ('P-1008', AUTO_NORMALIZED) when preferred_separator='-'
    """
    if value is None:
        return None, ValidationStatus.WARNING, "missing_identifier"

    raw = str(value).strip()
    if not raw:
        return None, ValidationStatus.WARNING, "missing_identifier"

    match = _PREFIX_NUM_RE.match(raw)
    if match:
        prefix = match.group(1).upper()
        digits = match.group(2)
        if preferred_separator is not None:
            canon = f"{prefix}{preferred_separator}{digits}"
        elif "-" in raw or "_" in raw or " " in raw:
            canon = f"{prefix}-{digits}"
        else:
            canon = f"{prefix}{digits}"

        status = ValidationStatus.VALID if canon == raw else ValidationStatus.AUTO_NORMALIZED
        return canon, status, "canonical_prefix_digits"

    canon = raw.upper() if raw.isascii() else raw
    status = ValidationStatus.VALID if canon == raw else ValidationStatus.AUTO_NORMALIZED
    return canon, status, "trim_and_uppercase"


def infer_preferred_separator(values: list[Any]) -> str | None:
    """Infer whether a column predominantly uses '-' or '' between prefix and digits."""
    hyphen_count = 0
    no_sep_count = 0
    for v in values:
        if v is None:
            continue
        s = str(v).strip()
        m = _PREFIX_NUM_RE.match(s)
        if not m:
            continue
        if "-" in s:
            hyphen_count += 1
        elif "_" not in s and " " not in s:
            no_sep_count += 1

    if hyphen_count > 0 and hyphen_count >= no_sep_count:
        return "-"
    if no_sep_count > hyphen_count:
        return ""
    return None
