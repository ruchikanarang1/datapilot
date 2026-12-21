from __future__ import annotations

import re
from typing import Iterable

from app.schemas.ingestion import PIICategory
from app.services.profiling.sensitivity import is_likely_sensitive

_VALUE_PATTERNS: list[tuple[PIICategory, re.Pattern[str]]] = [
    (PIICategory.EMAIL, re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")),
    (PIICategory.SSN, re.compile(r"^\d{3}-\d{2}-\d{4}$")),
    (PIICategory.CREDIT_CARD, re.compile(r"^(?:\d[ -]*?){13,19}$")),
    (PIICategory.IBAN, re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")),
    (PIICategory.IP_ADDRESS, re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")),
    (
        PIICategory.PHONE,
        re.compile(r"^(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}$"),
    ),
]

_NAME_CATEGORY_HINTS: list[tuple[PIICategory, re.Pattern[str]]] = [
    (PIICategory.PASSWORD if hasattr(PIICategory, "PASSWORD") else PIICategory.SECRET, re.compile(r"(password|passwd|secret|token|api_key)", re.I)),
    (PIICategory.EMAIL, re.compile(r"(email|e_mail)", re.I)),
    (PIICategory.PHONE, re.compile(r"(phone|mobile|telephone)", re.I)),
    (PIICategory.SSN, re.compile(r"(ssn|social_security|passport)", re.I)),
    (PIICategory.CREDIT_CARD, re.compile(r"(credit_card|card_number|cvv)", re.I)),
    (PIICategory.IBAN, re.compile(r"(bank_account|iban|account_number)", re.I)),
    (PIICategory.DOB, re.compile(r"(date_of_birth|dob|birth_date)", re.I)),
    (PIICategory.ADDRESS, re.compile(r"(address|street_address)", re.I)),
    (PIICategory.NAME, re.compile(r"(first_name|last_name|full_name)", re.I)),
    (PIICategory.SALARY, re.compile(r"(salary|compensation|income)", re.I)),
]


def detect_pii_category(
    column_name: str,
    sample_values: Iterable[object],
) -> PIICategory:
    """Detect PII using both existing sensitivity rules and value-level regexes."""
    if is_likely_sensitive(column_name):
        for category, pattern in _NAME_CATEGORY_HINTS:
            if pattern.search(column_name):
                return category
        return PIICategory.SECRET

    non_empty = [str(v).strip() for v in sample_values if v is not None and str(v).strip()]
    if not non_empty:
        return PIICategory.NONE

    for category, pattern in _VALUE_PATTERNS:
        matches = sum(1 for val in non_empty if pattern.match(val))
        if matches == 0:
            continue
        if category in (PIICategory.SSN, PIICategory.CREDIT_CARD, PIICategory.IBAN):
            return category
        if matches / len(non_empty) >= 0.25:
            return category

    return PIICategory.NONE


_INLINE_REDACT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("[REDACTED:EMAIL]", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("[REDACTED:SSN]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("[REDACTED:CARD]", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
    ("[REDACTED:PHONE]", re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")),
    ("[REDACTED:SECRET]", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b")),
]


def redact_samples(
    sample_values: Iterable[object],
    pii_category: PIICategory,
    *,
    limit: int = 5,
) -> list[str]:
    """Return LLM-safe sample values (fully masked if PII, inline-scrubbed before truncation otherwise)."""
    if pii_category != PIICategory.NONE:
        return [f"[REDACTED:{pii_category.value.upper()}]"]

    seen: list[str] = []
    for val in sample_values:
        if val is None:
            continue
        text = str(val).strip()
        if not text:
            continue
        for tok, pat in _INLINE_REDACT_PATTERNS:
            text = pat.sub(tok, text)
        if len(text) > 64:
            text = text[:61] + "..."
        if text not in seen:
            seen.append(text)
        if len(seen) >= limit:
            break
    return seen


def infer_format_mask(sample_values: Iterable[object], sql_type: str) -> str | None:
    """Return a compact structural mask (e.g., YYYY-MM-DD) for LLM context."""
    if sql_type == "DATE":
        return "YYYY-MM-DD"
    if sql_type == "TIMESTAMP":
        return "YYYY-MM-DD HH:MM:SS"
    if sql_type.startswith("NUMERIC"):
        return "###.##"
    if sql_type in ("BIGINT", "INTEGER"):
        return "###"
    for val in sample_values:
        if val is not None and str(val).strip():
            s = str(val).strip()
            if len(s) <= 24:
                return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "#", s))
            return None
    return None
