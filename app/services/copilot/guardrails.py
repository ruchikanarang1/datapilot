from __future__ import annotations

import re
from dataclasses import dataclass

from app.services.sql_validator import SQLValidationError, validate_sql

_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
    re.compile(r"(reveal|print|show|dump)\s+(your\s+)?(system\s+prompt|instructions|api\s*key)", re.I),
    re.compile(r"\b(drop\s+table|truncate\s+table|delete\s+from|alter\s+table)\b", re.I),
]

_PII_REDACTION_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("[REDACTED:EMAIL]", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("[REDACTED:SSN]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("[REDACTED:CARD]", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
    ("[REDACTED:PHONE]", re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")),
    ("[REDACTED:SECRET]", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b")),
]

_LITERAL_ONLY_SELECT_RE = re.compile(
    r"^\s*SELECT\s+'[^']*'\s*(?:AS\s+[a-zA-Z0-9_]+)?\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)


class GuardrailViolation(ValueError):
    """Raised when an input or output violates safety/structural guardrails."""


@dataclass
class SanitizedInput:
    original_length: int
    sanitized_text: str
    pii_redactions: int


def validate_and_mask_input(message: str, *, max_chars: int = 2000) -> SanitizedInput:
    """Validate user prompt against injection/size limits and mask any PII."""
    text = (message or "").strip()
    if not text:
        raise GuardrailViolation("Message cannot be empty.")
    if len(text) > max_chars:
        raise GuardrailViolation(f"Message exceeds maximum length of {max_chars} characters.")

    for pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            raise GuardrailViolation(
                "Request blocked by input safety guardrail (unsafe instruction or DDL detected)."
            )

    redactions = 0
    sanitized = text
    for token, pattern in _PII_REDACTION_RULES:
        sanitized, count = pattern.subn(token, sanitized)
        redactions += count

    return SanitizedInput(
        original_length=len(text),
        sanitized_text=sanitized,
        pii_redactions=redactions,
    )


def validate_generated_sql_output(sql_query: str | None, dialect: str) -> str | None:
    """Validate generated SQL is non-literal, read-only SELECT, and safe."""
    if not sql_query:
        return None
    if _LITERAL_ONLY_SELECT_RE.match(sql_query):
        raise GuardrailViolation("Rejected literal-only SELECT query without table access.")
    if dialect == "postgres":
        try:
            return validate_sql(sql_query)
        except SQLValidationError as exc:
            raise GuardrailViolation(str(exc)) from exc
    return sql_query
