from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import polars as pl

from app.services.ingestion.operators.categorical import CITY_COUNTRY_REF
from app.services.ingestion.operators.provenance import ValidationStatus


@dataclass
class BusinessValidationSummary:
    valid_rows: int = 0
    warnings: list[str] = field(default_factory=list)
    invalid_records: int = 0
    requires_review_records: int = 0


def validate_financial_row(
    *,
    quantity: float | None,
    unit_price: float | None,
    gross_sales: float | None,
    discount: float | None = None,
    net_sales: float | None = None,
    tolerance: float = 0.05,
) -> tuple[ValidationStatus, str]:
    """Reconcile ExpectedGross = Qty * UnitPrice and ExpectedNet = Gross * (1 - Discount)."""
    if unit_price is not None and unit_price < 0:
        return ValidationStatus.INVALID, "negative_unit_price"
    if quantity is not None and quantity < 0:
        return ValidationStatus.INVALID, "negative_quantity"
    if quantity is None or unit_price is None or gross_sales is None:
        return ValidationStatus.WARNING, "missing_financial_input"

    expected_gross = quantity * unit_price
    if abs(expected_gross - gross_sales) > max(tolerance, abs(expected_gross) * 0.01):
        return (
            ValidationStatus.REQUIRES_REVIEW,
            f"gross_mismatch:expected_{round(expected_gross, 2)}_got_{round(gross_sales, 2)}",
        )

    if net_sales is not None and discount is not None:
        expected_net = gross_sales * (1.0 - discount)
        if abs(expected_net - net_sales) > max(tolerance, abs(expected_net) * 0.01):
            return (
                ValidationStatus.REQUIRES_REVIEW,
                f"net_mismatch:expected_{round(expected_net, 2)}_got_{round(net_sales, 2)}",
            )

    return ValidationStatus.RECONCILED, "financial_reconciled"


def validate_marketing_row(
    *,
    impressions: float | None,
    clicks: float | None,
    conversions: float | None,
) -> tuple[ValidationStatus, str]:
    """Validate marketing funnel invariants (impressions >= 0, clicks <= impressions, conversions >= 0)."""
    if impressions is not None and impressions < 0:
        return ValidationStatus.INVALID, "negative_impressions"
    if conversions is not None and conversions < 0:
        return ValidationStatus.INVALID, "negative_conversions"
    if impressions is not None and clicks is not None and clicks > impressions:
        return ValidationStatus.REQUIRES_REVIEW, "clicks_exceed_impressions"
    return ValidationStatus.VALID, "marketing_valid"


def validate_city_country_pair(city: Any, country: Any) -> tuple[ValidationStatus, str]:
    """Validate city-country pair against CITY_COUNTRY_REF without silently overwriting."""
    if not city or not country:
        return ValidationStatus.VALID, "incomplete_geo"
    expected_country = CITY_COUNTRY_REF.get(str(city).strip().lower())
    if expected_country and expected_country != str(country).strip().upper():
        return (
            ValidationStatus.REQUIRES_REVIEW,
            f"city_country_conflict:{city}_is_in_{expected_country}_not_{country}",
        )
    return ValidationStatus.VALID, "geo_valid"


def validate_return_against_order(
    *,
    return_qty: float | None,
    purchased_qty: float | None,
    return_date: Any,
    order_date: Any,
    refund_currency: str | None,
    order_currency: str | None,
) -> list[str]:
    """Validate a return line against its parent order line."""
    issues: list[str] = []
    if return_qty is not None and return_qty <= 0:
        issues.append("non_positive_return_quantity")
    if return_qty is not None and purchased_qty is not None and return_qty > purchased_qty:
        issues.append(f"return_qty_{return_qty}_exceeds_purchased_{purchased_qty}")
    if return_date is not None and order_date is not None and return_date < order_date:
        issues.append("return_date_before_order_date")
    if refund_currency and order_currency and refund_currency.upper() != order_currency.upper():
        issues.append(f"currency_mismatch:{refund_currency}_vs_{order_currency}")
    return issues


def validate_dataframe_business_rules(df: pl.DataFrame, sheet_name: str) -> BusinessValidationSummary:
    """Run applicable financial, marketing, and geo validations on a standardized DataFrame."""
    summary = BusinessValidationSummary()
    cols = set(df.columns)

    rows = df.to_dicts()
    for idx, row in enumerate(rows):
        # Financial reconciliation if columns exist
        if {"qty", "unit_price", "gross_sales"}.issubset(cols) or {"quantity", "unit_price", "gross_sales"}.issubset(cols):
            q = row.get("qty", row.get("quantity"))
            status, note = validate_financial_row(
                quantity=float(q) if q is not None else None,
                unit_price=float(row["unit_price"]) if row.get("unit_price") is not None else None,
                gross_sales=float(row["gross_sales"]) if row.get("gross_sales") is not None else None,
                discount=float(row["discount"]) if row.get("discount") is not None else None,
                net_sales=float(row["net_sales"]) if row.get("net_sales") is not None else None,
            )
            if status == ValidationStatus.INVALID:
                summary.invalid_records += 1
                summary.warnings.append(f"{sheet_name} row {idx + 1}: {note}")
            elif status == ValidationStatus.REQUIRES_REVIEW:
                summary.requires_review_records += 1
                summary.warnings.append(f"{sheet_name} row {idx + 1}: {note}")

        # Marketing funnel checks
        if {"impressions", "clicks"}.issubset(cols):
            status, note = validate_marketing_row(
                impressions=float(row["impressions"]) if row.get("impressions") is not None else None,
                clicks=float(row["clicks"]) if row.get("clicks") is not None else None,
                conversions=float(row["conversions"]) if row.get("conversions") is not None else None,
            )
            if status == ValidationStatus.INVALID:
                summary.invalid_records += 1
                summary.warnings.append(f"{sheet_name} row {idx + 1}: {note}")
            elif status == ValidationStatus.REQUIRES_REVIEW:
                summary.requires_review_records += 1
                summary.warnings.append(f"{sheet_name} row {idx + 1}: {note}")

        # Geo consistency
        if {"city", "country"}.issubset(cols):
            status, note = validate_city_country_pair(row.get("city"), row.get("country"))
            if status == ValidationStatus.REQUIRES_REVIEW:
                summary.requires_review_records += 1
                summary.warnings.append(f"{sheet_name} row {idx + 1}: {note}")

    summary.valid_rows = max(0, len(rows) - summary.invalid_records - summary.requires_review_records)
    # Keep warnings bounded so report stays readable
    summary.warnings = summary.warnings[:25]
    return summary
