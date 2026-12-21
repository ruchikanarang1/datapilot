from __future__ import annotations

from copy import deepcopy

from app.schemas.cleaning_plan import (
    CleaningPlan,
    ColumnCleaningDecision,
    SemanticRole,
)
from app.schemas.ingestion import PIICategory
from app.services.ingestion.evidence_profiler import (
    build_batch_evidence_profile,
    profile_sheet_evidence,
)
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.operator_registry import default_operator_registry


def test_clinical_trial_and_fk_vs_shared_category_overlap():
    visits = ParsedSheet(
        sheet_id="clinical_visits",
        source_file="trial_data.xlsx",
        sheet_name="Visits",
        headers=["subj_no", "enroll_dt", "dosage", "arm", "adverse_evt_flag", "patient_email", "country"],
        rows=[
            ["s001", "03/04/2025", "250 mg", "PLACEBO", "Yes", "p1@trial.org", "India"],
            ["S001", "2025-04-10", "500 mg", "placebo", "No", "p1@trial.org", "Singapore"],
            ["S002", "15/04/2025", "250 mg", "Active-A", "Y", "p2@trial.org", "Malaysia"],
            ["S002", "16/04/2025", "250 mg", "Active-A", "Y", "p2@trial.org", "India"],
        ],
        header_row_index=0,
    )
    subjects = ParsedSheet(
        sheet_id="clinical_subjects",
        source_file="trial_data.xlsx",
        sheet_name="Subjects",
        headers=["participant_code", "country"],
        rows=[
            ["S001", "India"],
            ["S002", "Singapore"],
            ["S003", "India"],
            ["S004", "Malaysia"],
        ],
        header_row_index=0,
    )

    raw_snapshot = deepcopy(visits.rows)
    batch = build_batch_evidence_profile([visits, subjects])
    assert visits.rows == raw_snapshot

    v_prof = {c.column_name: c for c in batch.sheets[0].columns}
    assert any(p.pattern_name == "identifier_prefix_digits" for p in v_prof["subj_no"].pattern_evidence)
    assert any(c.code == "case_variants_present" for c in v_prof["subj_no"].contradictions)
    assert any(p.pattern_name == "number_with_trailing_unit" for p in v_prof["dosage"].pattern_evidence)
    assert "mg" in v_prof["dosage"].discovered_unit_tokens
    assert any(c.code == "ambiguous_day_month_dates" for c in v_prof["enroll_dt"].contradictions)

    assert v_prof["patient_email"].is_pii is True
    assert v_prof["patient_email"].pii_category == PIICategory.EMAIL

    # subj_no -> participant_code is a real FK candidate; country <-> country is shared_category
    fk_overlaps = [o for o in batch.cross_sheet_overlaps if o.source_column == "subj_no" and o.target_column == "participant_code"]
    cat_overlaps = [o for o in batch.cross_sheet_overlaps if o.source_column == "country" and o.target_column == "country"]
    assert fk_overlaps and fk_overlaps[0].likely_relationship_kind == "fk_candidate"
    assert cat_overlaps and cat_overlaps[0].likely_relationship_kind == "shared_category"


def test_unfamiliar_units_locales_and_three_letter_tokens():
    telemetry = ParsedSheet(
        sheet_id="telemetry",
        source_file="sensors.xlsx",
        sheet_name="Sensors",
        headers=["reading", "temp", "voltage", "code_token", "recorded_at"],
        rows=[
            ["150 mcg", "37.2 °C", "1,234.56", "USD", "23 Jun 2025"],
            ["200 mcg", "38.1 °C", "12,34", "ABC", "24 Jun 2025"],
            ["120 psi", "98 mmHg", "45.00", "INR", "25 Jun 2025"],
        ],
        header_row_index=0,
    )
    prof = profile_sheet_evidence(telemetry)
    cols = {c.column_name: c for c in prof.columns}

    # Unseen units discovered dynamically without hardcoding them
    assert set(["mcg", "psi"]).issubset(set(cols["reading"].discovered_unit_tokens))
    assert set(["°C", "mmHg"]).issubset(set(cols["temp"].discovered_unit_tokens))

    # Competing numeric locales detected
    assert any(c.code == "competing_numeric_locales" for c in cols["voltage"].contradictions)

    # Three-letter tokens: 'ABC' is NOT validated as ISO currency, only 'USD' and 'INR'
    assert cols["code_token"].validated_iso_currencies == ["INR", "USD"]
    assert any(p.pattern_name == "temporal_text_month_date" for p in cols["recorded_at"].pattern_evidence)


def test_logistics_and_retail_contradictions():
    logistics = ParsedSheet(
        sheet_id="fleet_shipments",
        source_file="fleet.xlsx",
        sheet_name="Shipments",
        headers=["shipment_ref", "pallet_wt", "fuel_surcharge", "eta_month"],
        rows=[
            ["SHP-101", "450 kg", "12%", "Jan-2025"],
            ["SHP-102", "320", "0.15", "2025/02"],
            ["SHP-103", "1200 g", "10%", "Mar-2025"],
        ],
        header_row_index=0,
    )
    retail = ParsedSheet(
        sheet_id="retail_orders",
        source_file="retail.xlsx",
        sheet_name="Orders",
        headers=["ord_id", "gross_amt"],
        rows=[["ORD-01", "$1,200.50"], ["ORD-02", "(45.00)"]],
        header_row_index=0,
    )
    batch = build_batch_evidence_profile([logistics, retail])
    log_cols = {c.column_name: c for c in batch.sheets[0].columns}
    ret_cols = {c.column_name: c for c in batch.sheets[1].columns}

    assert any(c.code == "mixed_embedded_units_and_bare_numbers" for c in log_cols["pallet_wt"].contradictions)
    assert any(c.code == "mixed_percent_and_numeric" for c in log_cols["fuel_surcharge"].contradictions)
    assert any(p.pattern_name == "temporal_monthly_period" for p in log_cols["eta_month"].pattern_evidence)
    assert any(p.pattern_name == "currency_symbol_amount" for p in ret_cols["gross_amt"].pattern_evidence)
    assert any(p.pattern_name == "accounting_negative" for p in ret_cols["gross_amt"].pattern_evidence)


def test_composite_candidate_key_and_composite_fd():
    sheet = ParsedSheet(
        sheet_id="comp",
        source_file="comp.xlsx",
        sheet_name="Customers",
        headers=["country", "cust_num", "cust_name"],
        rows=[
            ["IN", "101", "Acme India"],
            ["IN", "102", "Beta India"],
            ["SG", "101", "Acme SG"],
            ["SG", "102", "Beta SG"],
        ],
        header_row_index=0,
    )
    prof = profile_sheet_evidence(sheet)
    assert "country" not in prof.candidate_keys
    assert "cust_num" not in prof.candidate_keys
    assert any(set(ck.columns) == {"country", "cust_num"} for ck in prof.composite_candidate_keys)
    assert any(
        set(fd.determinant_columns) == {"country", "cust_num"}
        and fd.dependent_columns == ["cust_name"]
        and fd.confidence == 1.0
        for fd in prof.functional_dependencies
    )


def test_sensitive_values_in_unexpected_free_text_after_row_50():
    rows = [[f"Order {i}", "Standard delivery"] for i in range(60)]
    # Inject PII at row 61 inside an innocently named 'notes' column
    rows.append(["Order 61", "Call me at 555-234-5678 or ceo@secretcorp.com"])

    sheet = ParsedSheet(
        sheet_id="free_text",
        source_file="notes.xlsx",
        sheet_name="Orders",
        headers=["label", "notes"],
        rows=rows,
        header_row_index=0,
    )
    prof = profile_sheet_evidence(sheet)
    notes_col = next(c for c in prof.columns if c.column_name == "notes")
    assert notes_col.cell_level_pii_redactions >= 2
    assert any(c.code == "inline_pii_in_free_text" for c in notes_col.contradictions)
    assert all("ceo@secretcorp.com" not in val and "555-234-5678" not in val for val, _ in notes_col.top_values_redacted)


def test_operator_registry_strict_validation_and_abstention():
    sheet = ParsedSheet(
        sheet_id="s1",
        source_file="a.xlsx",
        sheet_name="S1",
        headers=["subj_no", "enroll_dt", "notes"],
        rows=[["S001", "2025-01-01", "ok"], ["S002", "2025-01-02", "ok"]],
        header_row_index=0,
    )
    evidence = build_batch_evidence_profile([sheet])

    # Every registered operator must have a callable handler
    for spec in default_operator_registry.list_specs():
        assert callable(spec.handler)

    # Reject invalid parameter value ("banana" for boolean) and unsupported role
    bad_plan = CleaningPlan(
        domain_summary="Clinical",
        column_decisions=[
            ColumnCleaningDecision(
                sheet_id="s1",
                column_name="enroll_dt",
                semantic_role=SemanticRole.TEMPORAL_DATE,
                inferred_meaning="Enrollment date",
                confidence=0.9,
                selected_operator="parse_temporal_or_period",
                parameters={"preserve_granularity": "banana"},
            ),
            ColumnCleaningDecision(
                sheet_id="s1",
                column_name="subj_no",
                semantic_role=SemanticRole.IDENTIFIER,
                inferred_meaning="Subject ID",
                confidence=0.9,
                selected_operator="normalize_boolean",  # Wrong role!
            ),
        ],
    )
    errors = default_operator_registry.validate_plan(bad_plan, evidence, require_complete_coverage=False)
    assert any("Invalid parameters" in e for e in errors)
    assert any("does not support semantic role" in e for e in errors)

    # Complete coverage enforcement: missing columns and missing table_decision must fail by default
    coverage_errors = default_operator_registry.validate_plan(bad_plan, evidence)
    assert any("Missing column_decision for 's1.notes'" in e for e in coverage_errors)
    assert any("Missing table_decision for sheet 's1'" in e for e in coverage_errors)

    # Explicit abstention with selected_operator=None and SemanticRole.UNKNOWN is valid
    abstain_plan = CleaningPlan(
        domain_summary="Clinical",
        column_decisions=[
            ColumnCleaningDecision(
                sheet_id="s1",
                column_name="notes",
                semantic_role=SemanticRole.UNKNOWN,
                inferred_meaning="Unstructured notes",
                confidence=0.4,
                selected_operator=None,
                abstain_or_review=True,
                review_reason="Ambiguous free-text field",
            )
        ],
    )
    assert default_operator_registry.validate_plan(abstain_plan, evidence, require_complete_coverage=False) == []


def _sheet(sheet_id: str, sheet_name: str, headers: list[str], rows: list[list[object]]) -> ParsedSheet:
    return ParsedSheet(
        sheet_id=sheet_id,
        source_file="test.xlsx",
        sheet_name=sheet_name,
        headers=headers,
        rows=rows,
        header_row_index=0,
    )


def test_adversarial_long_text_and_multi_pii_detection():
    """Issue 6: Full-length PII scrubbing beyond 80 chars, multi-PII per cell, and >50-row column detection."""
    from app.services.ingestion.pii_guard import detect_pii_category

    # 1. Long free text (>120 chars) with email + phone + SSN at the tail
    long_note = ("X" * 95) + " contact alice@example.com or +1-415-555-0199 ssn 123-45-6789"
    sheet = _sheet(
        "adv",
        "Notes",
        ["id", "remarks"],
        [
            ["1", long_note],
            ["2", "Normal comment without sensitive tokens"],
        ],
    )
    prof = profile_sheet_evidence(sheet)
    remarks_col = next(c for c in prof.columns if c.column_name == "remarks")
    assert remarks_col.cell_level_pii_redactions >= 3
    for tv, _ in remarks_col.top_values_redacted:
        assert "alice@example.com" not in tv
        assert "555-0199" not in tv
        assert "123-45-6789" not in tv

    # 2. Column where first 50 rows are benign text, remaining 100 rows are emails (>60% overall)
    vals = ["ok"] * 50 + [f"user{i}@corp.com" for i in range(100)]
    assert detect_pii_category("contact_info", vals) != "none"


def test_search_coverage_and_overlap_without_15_cutoff():
    """Issues 4 & 5: SearchCoverageMetadata reports boundedness; >15 shared categories are not forced coincidental."""
    # 10 non-key columns -> composite key search is bounded (>8)
    headers = [f"attr_{i}" for i in range(10)]
    rows = [[f"v{r % 3}_{i}" for i in range(10)] for r in range(6)]
    wide_sheet = _sheet("wide", "Wide", headers, rows)
    prof = profile_sheet_evidence(wide_sheet)
    assert prof.search_coverage.composite_key_search_bounded is True
    assert prof.search_coverage.composite_key_eligible_columns == 10
    assert prof.search_coverage.composite_key_columns_evaluated == 8

    # Shared category with 20 distinct values (previously failed <= 15 cutoff)
    cats = [f"cat_{i:02d}" for i in range(20)]
    s1 = _sheet("s1", "A", ["id", "tag"], [[f"A{i}", cats[i % 20]] for i in range(100)])
    s2 = _sheet("s2", "B", ["id", "tag"], [[f"B{i}", cats[i % 20]] for i in range(100)])
    batch = build_batch_evidence_profile([s1, s2])
    tag_ov = next(
        o for o in batch.cross_sheet_overlaps if o.source_column == "tag" and o.target_column == "tag"
    )
    assert tag_ov.likely_relationship_kind == "shared_category"
    assert tag_ov.physical_type_compatible is True
    assert tag_ov.distinct_source == 20


def test_operator_registry_runtime_execution_and_plan_references():
    """Issue 3: execute_operator validates inputs & output_schema; validate_plan checks table/cross-table/investigations."""
    from app.schemas.cleaning_plan import (
        CrossTableRule,
        CrossTableRuleType,
        InvestigationRequest,
        InvestigationRequestType,
        TableCleaningDecision,
    )

    out_num = default_operator_registry.execute_operator(
        "coerce_numeric_or_financial", {"value": "(1,250.50)"}, {"allow_negative": True, "decimal_separator": "."}
    )
    assert out_num.value == -1250.5

    out_meas = default_operator_registry.execute_operator(
        "parse_measurement_with_unit", {"raw_value": "2500 g"}, {"canonical_unit": "kg"}
    )
    assert out_meas.value == 2.5

    sheet = _sheet("s1", "Orders", ["order_id", "amount"], [["O1", "10.0"], ["O2", "20.0"]])
    evidence = build_batch_evidence_profile([sheet])

    bad_ref_plan = CleaningPlan(
        profile_version="9.9",
        domain_summary="Test",
        table_decisions=[
            TableCleaningDecision(
                sheet_id="s1",
                entity_name="Orders",
                grain_description="One row per order",
                business_key_columns=["nonexistent_col"],
            )
        ],
        cross_table_rules=[
            CrossTableRule(
                rule_type=CrossTableRuleType.FK_REFERENCE,
                source_sheet="s1",
                source_columns=["missing_src"],
                target_sheet="s1",
                target_columns=["order_id"],
                confidence=0.9,
            )
        ],
        investigation_requests=[
            InvestigationRequest(
                request_type=InvestigationRequestType.FETCH_DISTINCT_VALUES,
                sheet_id="s1",
                columns=["ghost_col"],
                reason="Test",
            )
        ],
    )
    errs = default_operator_registry.validate_plan(bad_ref_plan, evidence, require_complete_coverage=False)
    assert any("profile_version" in e for e in errs)
    assert any("Business key column 'nonexistent_col'" in e for e in errs)
    assert any("Unknown source_column 'missing_src'" in e for e in errs)
    assert any("Unknown column 'ghost_col'" in e for e in errs)


def test_order_lines_composite_key_and_provenance_execution():
    """Issue 7 & Provenance: Order-lines composite key avoids false duplicate conflict; full provenance tracked."""
    from app.agents.cleaning_planner import build_evidence_driven_fallback_plan
    from app.services.ingestion.plan_executor import execute_cleaning_plan

    orders_lines = _sheet(
        "ol",
        "Order Lines",
        ["order_id", "line_no", "sku", "active_flag", "unit_price"],
        [
            ["ord-001", "1", "P1001", "Active", "$25.00"],
            ["ORD-001", "2", "p-1002", "Yes", "15.50"],
            ["ORD-002", "1", "P1001", "No", "(10.00)"],
            ["ORD-002", "2", "p-1002", "Yes", "15.50"],
        ],
    )
    evidence = build_batch_evidence_profile([orders_lines])
    plan = build_evidence_driven_fallback_plan(evidence)
    assert plan.validation_passed is True
    tdec = next(t for t in plan.table_decisions if t.sheet_id == "ol")
    assert set(tdec.business_key_columns) == {"order_id", "line_no"}

    dfs, profiles, col_types, prov_map, post_warnings = execute_cleaning_plan(
        [orders_lines], evidence, plan
    )
    assert "ol" in dfs
    assert profiles[0].provenance_summary["total_transformations"] > 0
    assert len(profiles[0].provenance_records) > 0
    assert not any("conflicting duplicate business key" in w for w in profiles[0].warnings)
    assert col_types["ol"]["active_flag"] == "BOOLEAN"
