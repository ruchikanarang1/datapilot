from __future__ import annotations

from typing import Any

from app.services.ingestion.operators.provenance import ValidationStatus

COUNTRY_CANONICAL_MAP: dict[str, str] = {
    "in": "IN",
    "ind": "IN",
    "india": "IN",
    "sg": "SG",
    "sgp": "SG",
    "singapore": "SG",
    "my": "MY",
    "mys": "MY",
    "malaysia": "MY",
    "us": "US",
    "usa": "US",
    "united states": "US",
    "uk": "GB",
    "gb": "GB",
    "united kingdom": "GB",
}

CHANNEL_ALIASES: dict[str, str] = {
    "ig": "Instagram",
    "instagram": "Instagram",
    "fb": "Facebook",
    "facebook": "Facebook",
    "search": "Search",
    "social": "Social",
    "affiliate": "Affiliate",
    "email": "Email",
    "direct": "Direct",
    "web": "Web",
}

CITY_COUNTRY_REF: dict[str, str] = {
    "hyderabad": "IN",
    "pune": "IN",
    "mumbai": "IN",
    "bengaluru": "IN",
    "bangalore": "IN",
    "delhi": "IN",
    "chennai": "IN",
    "singapore": "SG",
    "kuala lumpur": "MY",
    "penang": "MY",
}

KNOWN_STATUS_MAP: dict[str, str] = {
    "returned": "Returned",
    "shipped": "Shipped",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
    "canceled": "Cancelled",
    "pending": "Pending",
    "approved": "Approved",
    "refunded": "Refunded",
    "closed": "Closed",
    "rejected": "Rejected",
    "in transit": "In Transit",
}


def normalize_categorical(
    value: Any,
    *,
    domain: str = "generic",
    aliases: dict[str, str] | None = None,
) -> tuple[str | None, ValidationStatus, str]:
    """Normalize categorical values using canonical dictionaries without blind fuzzy merging."""
    if value is None:
        return None, ValidationStatus.VALID, "null"

    raw = " ".join(str(value).strip().split())
    if not raw:
        return None, ValidationStatus.VALID, "empty"

    low = raw.lower()
    lookup = dict(aliases or {})
    if domain == "country":
        lookup = {**COUNTRY_CANONICAL_MAP, **lookup}
    elif domain == "channel":
        lookup = {**CHANNEL_ALIASES, **lookup}
    elif domain == "status":
        lookup = {**KNOWN_STATUS_MAP, **lookup}
    elif domain == "city":
        if low in CITY_COUNTRY_REF:
            canon = low.title()
            status = ValidationStatus.VALID if canon == raw else ValidationStatus.AUTO_NORMALIZED
            return canon, status, "city_reference_dict"
        return raw, ValidationStatus.REQUIRES_REVIEW, "unknown_city_preserved"

    if low in lookup:
        canon = lookup[low]
        status = ValidationStatus.VALID if canon == raw else ValidationStatus.AUTO_NORMALIZED
        return canon, status, f"{domain}_canonical_dict"

    # For generic categories/segments/markets: normalize casing only when purely case variant
    if domain in ("category", "market", "segment", "generic"):
        canon = raw.title() if (raw.isupper() or raw.islower()) else raw
        status = ValidationStatus.VALID if canon == raw else ValidationStatus.AUTO_NORMALIZED
        return canon, status, "case_normalization"

    return raw, ValidationStatus.REQUIRES_REVIEW, f"unknown_{domain}_preserved"
