from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from app.services.ingestion.operators.provenance import ValidationStatus

_ISO_CURRENCIES = frozenset({"USD", "INR", "SGD", "MYR", "EUR", "GBP", "AUD", "CAD", "JPY"})
_SYMBOL_TO_ISO = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "s$": "SGD", "rm": "MYR"}

_TRUE_TOKENS = frozenset({"true", "yes", "y", "active", "enabled", "1", "1.0"})
_FALSE_TOKENS = frozenset({"false", "no", "n", "inactive", "disabled", "0", "0.0"})

_MONTH_TEXT_RE = re.compile(r"^\s*([A-Za-z]{3,9})[\s/-](\d{4})\s*$")
_YEAR_MONTH_RE = re.compile(r"^\s*(\d{4})[/-](\d{1,2})\s*$")
_SLASH_DATE_RE = re.compile(r"^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})\s*$")


def normalize_currency_code(
    value: Any,
    *,
    context_country: str | None = None,
) -> tuple[str | None, ValidationStatus, str]:
    """Standardize ISO currency codes and flag ambiguous aliases like 'Rs'."""
    if value is None:
        return None, ValidationStatus.VALID, "null"

    raw = str(value).strip()
    if not raw:
        return None, ValidationStatus.VALID, "empty"

    upper = raw.upper()
    if upper in _ISO_CURRENCIES:
        status = ValidationStatus.VALID if raw == upper else ValidationStatus.AUTO_NORMALIZED
        return upper, status, "iso_uppercase"

    low = raw.lower()
    if low in _SYMBOL_TO_ISO:
        return _SYMBOL_TO_ISO[low], ValidationStatus.AUTO_NORMALIZED, "symbol_to_iso"

    if low in ("rs", "rs.", "rupees"):
        if context_country and context_country.upper() in ("IN", "INDIA"):
            return "INR", ValidationStatus.RECONCILED, "rs_resolved_via_india_context"
        return raw, ValidationStatus.REQUIRES_REVIEW, "ambiguous_currency_rs"

    return raw, ValidationStatus.REQUIRES_REVIEW, f"unknown_currency:{raw}"


def parse_discount(value: Any) -> tuple[float | None, ValidationStatus, str]:
    """Parse discount ratios ('15%' -> 0.15, '0.15' -> 0.15) and flag bare whole numbers."""
    if value is None:
        return None, ValidationStatus.VALID, "null"

    raw = str(value).strip()
    if not raw or raw.lower() in ("na", "n/a", "-", "null", "none"):
        return None, ValidationStatus.VALID, "null_token"

    if raw.endswith("%"):
        try:
            ratio = round(float(raw[:-1].strip()) / 100.0, 6)
            if 0.0 <= ratio <= 1.0:
                return ratio, ValidationStatus.AUTO_NORMALIZED, "percent_string_to_ratio"
            return ratio, ValidationStatus.INVALID, "discount_out_of_range"
        except ValueError:
            return None, ValidationStatus.INVALID, "unparseable_discount"

    try:
        num = float(raw)
    except ValueError:
        return None, ValidationStatus.INVALID, "unparseable_discount"

    if 0.0 <= num <= 1.0:
        return num, ValidationStatus.VALID, "ratio_in_range"

    if 1.0 < num <= 100.0:
        return num, ValidationStatus.REQUIRES_REVIEW, "ambiguous_bare_number_percent_vs_ratio"

    return num, ValidationStatus.INVALID, "discount_out_of_range"


def normalize_boolean(value: Any) -> tuple[bool | None, ValidationStatus, str]:
    """Normalize explicit boolean tokens without defaulting unknown values to False."""
    if value is None:
        return None, ValidationStatus.VALID, "null"
    if isinstance(value, bool):
        return value, ValidationStatus.VALID, "native_bool"

    raw = str(value).strip().lower()
    if not raw:
        return None, ValidationStatus.VALID, "empty"
    if raw in _TRUE_TOKENS:
        return True, ValidationStatus.AUTO_NORMALIZED, "true_token"
    if raw in _FALSE_TOKENS:
        return False, ValidationStatus.AUTO_NORMALIZED, "false_token"

    return None, ValidationStatus.REQUIRES_REVIEW, f"unknown_boolean:{value}"


def parse_period_or_date(
    value: Any,
) -> tuple[date | None, str, ValidationStatus, str]:
    """Parse monthly periods ('Jan-2025', '2025/01' -> 2025-01-01, 'month') and flag ambiguous dates."""
    if value is None:
        return None, "unknown", ValidationStatus.VALID, "null"
    if isinstance(value, datetime):
        return value.date(), "day", ValidationStatus.VALID, "native_datetime"
    if isinstance(value, date):
        return value, "day", ValidationStatus.VALID, "native_date"

    raw = str(value).strip()
    if not raw:
        return None, "unknown", ValidationStatus.VALID, "empty"

    # Monthly: Jan-2025 / January 2025
    m_txt = _MONTH_TEXT_RE.match(raw)
    if m_txt:
        for fmt in ("%b-%Y", "%B-%Y"):
            try:
                dt = datetime.strptime(f"{m_txt.group(1)}-{m_txt.group(2)}", fmt).date()
                return dt.replace(day=1), "month", ValidationStatus.AUTO_NORMALIZED, "monthly_period_normalized"
            except ValueError:
                continue

    # Monthly: 2025/01 or 2025-01
    m_ym = _YEAR_MONTH_RE.match(raw)
    if m_ym:
        yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
        if 1 <= mo <= 12:
            return date(yr, mo, 1), "month", ValidationStatus.AUTO_NORMALIZED, "monthly_ym_normalized"

    # Ambiguous DD/MM/YYYY vs MM/DD/YYYY check
    m_slash = _SLASH_DATE_RE.match(raw)
    if m_slash:
        p1, p2, yr = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
        if p1 <= 12 and p2 <= 12 and p1 != p2:
            return date(yr, p1, p2), "day", ValidationStatus.REQUIRES_REVIEW, "ambiguous_day_month_order"
        if p1 > 12 and p2 <= 12:
            return date(yr, p2, p1), "day", ValidationStatus.AUTO_NORMALIZED, "dmy_parsed"
        if p2 > 12 and p1 <= 12:
            return date(yr, p1, p2), "day", ValidationStatus.AUTO_NORMALIZED, "mdy_parsed"

    # Standard ISO date/timestamp
    try:
        iso_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        gran = "month" if (iso_dt.day == 1 and iso_dt.hour == 0 and iso_dt.minute == 0) else "day"
        return iso_dt.date(), gran, ValidationStatus.AUTO_NORMALIZED, "iso_parsed"
    except ValueError:
        pass

    return None, "unknown", ValidationStatus.INVALID, f"unparseable_date:{raw}"
