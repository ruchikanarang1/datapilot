from __future__ import annotations

from datetime import date

import polars as pl

from app.services.ingestion.business_validator import (
    validate_city_country_pair,
    validate_financial_row,
    validate_marketing_row,
    validate_return_against_order,
)
from app.services.ingestion.cleaner import clean_and_profile_sheet
from app.services.ingestion.entity_resolution import resolve_duplicates
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.operators import (
    ValidationStatus,
    infer_preferred_separator,
    normalize_boolean,
    normalize_categorical,
    normalize_currency_code,
    normalize_identifier,
    parse_discount,
    parse_period_or_date,
    parse_weight_measurement,
)


def test_identifier_normalization_and_separator_inference():
    pref = infer_preferred_separator(["P-1010", "P-1009", "P1008"])
    assert pref == "-"
    c1, s1, _ = normalize_identifier("P1008", preferred_separator=pref)
    assert c1 == "P-1008" and s1 == ValidationStatus.AUTO_NORMALIZED

    c2, _, _ = normalize_identifier("c0113", preferred_separator="")
    assert c2 == "C0113"

    c3, _, _ = normalize_identifier(" ord-00029 ", preferred_separator="-")
    assert c3 == "ORD-00029"


def test_categorical_country_channel_and_city_normalization():
    assert normalize_categorical("IG", domain="channel")[0] == "Instagram"
    assert normalize_categorical("instagram", domain="channel")[0] == "Instagram"
    assert normalize_categorical("RETURNED", domain="status")[0] == "Returned"
    assert normalize_categorical("India", domain="country")[0] == "IN"
    assert normalize_categorical("in", domain="country")[0] == "IN"
    assert normalize_categorical("HYDERABAD", domain="city")[0] == "Hyderabad"

    _, status, _ = normalize_categorical("Atlantis", domain="city")
    assert status == ValidationStatus.REQUIRES_REVIEW


def test_currency_and_discount_operators():
    assert normalize_currency_code("inr")[0] == "INR"
    _, rs_status, _ = normalize_currency_code("Rs")
    assert rs_status == ValidationStatus.REQUIRES_REVIEW
    assert normalize_currency_code("Rs", context_country="IN")[0] == "INR"

    assert parse_discount("15%")[0] == 0.15
    assert parse_discount("0.15")[0] == 0.15
    _, bare_status, _ = parse_discount(15)
    assert bare_status == ValidationStatus.REQUIRES_REVIEW


def test_measurement_boolean_and_period_operators():
    kg, unit, _, _ = parse_weight_measurement("2400 g")
    assert kg == 2.4 and unit == "kg"

    _, _, conflict_status, _ = parse_weight_measurement("3.42 kg", "lb")
    assert conflict_status == ValidationStatus.REQUIRES_REVIEW

    assert normalize_boolean("Active")[0] is True
    assert normalize_boolean("1.0")[0] is True
    assert normalize_boolean("No")[0] is False
    unk_val, unk_status, _ = normalize_boolean("Maybe")
    assert unk_val is None and unk_status == ValidationStatus.REQUIRES_REVIEW

    dt, gran, _, _ = parse_period_or_date("Jan-2025")
    assert dt == date(2025, 1, 1) and gran == "month"

    _, _, ambig_status, _ = parse_period_or_date("03/04/2025")
    assert ambig_status == ValidationStatus.REQUIRES_REVIEW


def test_entity_resolution_preserves_conflicting_business_keys():
    df = pl.DataFrame(
        {
            "customer_id": ["C0007", "C0007", "C0008", "C0008"],
            "name": ["Alice", "Alicia", "Bob", "Bob"],
        }
    )
    res = resolve_duplicates(df, business_key="customer_id")
    # Exact duplicate C0008 removed, conflicting C0007 retained & flagged
    assert res.exact_duplicates_removed == 1
    assert res.dataframe.height == 3
    assert "C0007" in res.conflicting_business_keys


def test_business_and_cross_sheet_validators():
    st_neg, _ = validate_financial_row(quantity=2, unit_price=-37.83, gross_sales=75.66)
    assert st_neg == ValidationStatus.INVALID

    st_mis, _ = validate_financial_row(quantity=2, unit_price=50.0, gross_sales=120.0)
    assert st_mis == ValidationStatus.REQUIRES_REVIEW

    st_ok, _ = validate_financial_row(
        quantity=2, unit_price=50.0, gross_sales=100.0, discount=0.1, net_sales=90.0
    )
    assert st_ok == ValidationStatus.RECONCILED

    st_mkt, _ = validate_marketing_row(impressions=100, clicks=150, conversions=5)
    assert st_mkt == ValidationStatus.REQUIRES_REVIEW

    st_geo, _ = validate_city_country_pair("Hyderabad", "SG")
    assert st_geo == ValidationStatus.REQUIRES_REVIEW

    ret_issues = validate_return_against_order(
        return_qty=5,
        purchased_qty=2,
        return_date=date(2025, 1, 1),
        order_date=date(2025, 1, 5),
        refund_currency="SGD",
        order_currency="INR",
    )
    assert len(ret_issues) == 3


def test_end_to_end_cleaner_and_idempotency():
    sheet = ParsedSheet(
        sheet_id="s_orders",
        source_file="retail.xlsx",
        sheet_name="Order Lines",
        headers=["Order ID", "Customer ID", "Status", "Channel", "Currency", "Discount", "Active"],
        rows=[
            ["ord-00029", "c0113", "RETURNED", "IG", "inr", "15%", "Active"],
            ["ORD-00029", "C0113", "returned", "instagram", "INR", "0.15", "Yes"],
        ],
        header_row_index=0,
    )
    df1, profile1, types1 = clean_and_profile_sheet(sheet)
    # Both rows normalize to the exact same canonical values -> 1 deduplicated row!
    assert df1.height == 1
    assert profile1.duplicate_rows_removed == 1
    assert types1["active"] == "BOOLEAN"
    row1 = df1.to_dicts()[0]
    assert row1["order_id"] == "ORD-00029"
    assert row1["customer_id"] == "C0113"
    assert row1["status"] == "Returned"
    assert row1["channel"] == "Instagram"
    assert row1["currency"] == "INR"
    assert row1["discount"] == 0.15
    assert row1["active"] is True

    # Idempotency: running cleaner a second time on the cleaned output produces identical data
    sheet2 = ParsedSheet(
        sheet_id="s_orders",
        source_file="retail.xlsx",
        sheet_name="Order Lines",
        headers=df1.columns,
        rows=[list(r.values()) for r in df1.to_dicts()],
        header_row_index=0,
    )
    df2, _, _ = clean_and_profile_sheet(sheet2)
    assert df2.to_dicts() == df1.to_dicts()
