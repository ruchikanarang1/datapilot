from __future__ import annotations

import asyncio
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("ANALYTICS_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("ANALYTICS_READER_DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/analytics")
os.environ.setdefault("GOOGLE_API_KEY", "test-key")

from app.schemas.semantic_understanding import BusinessRole, TableKind
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding


@dataclass
class LabelledColumn:
    column_name: str
    expected_role: BusinessRole
    expected_key_part: str = "none"


@dataclass
class LabelledTable:
    category: str
    sheet: ParsedSheet
    expected_kind: TableKind
    expected_grain_keys: list[str]
    expected_unresolved: bool
    columns: list[LabelledColumn]


def _build_labelled_eval_dataset() -> list[LabelledTable]:
    """Independently labelled 10-category benchmark for Phase 2.1 evaluation."""
    return [
        LabelledTable(
            category="transactional",
            sheet=ParsedSheet(
                sheet_id="ev_invoices",
                source_file="eval.xlsx",
                sheet_name="Invoices",
                headers=["inv_id", "inv_dt", "cust_ref", "net_amt", "paid_flag"],
                rows=[
                    ["INV-101", "2026-01-05", "C01", "$250.00", "Yes"],
                    ["INV-102", "2026-01-06", "C02", "$410.50", "No"],
                    ["INV-103", "2026-01-07", "C01", "$120.00", "Yes"],
                    ["INV-104", "2026-01-08", "C03", "$890.00", "Yes"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.TRANSACTIONAL,
            expected_grain_keys=["inv_id"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("inv_id", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("inv_dt", BusinessRole.TIMESTAMP),
                LabelledColumn("cust_ref", BusinessRole.IDENTIFIER),
                LabelledColumn("net_amt", BusinessRole.MEASURE),
                LabelledColumn("paid_flag", BusinessRole.STATUS),
            ],
        ),
        LabelledTable(
            category="master_reference",
            sheet=ParsedSheet(
                sheet_id="ev_suppliers",
                source_file="eval.xlsx",
                sheet_name="Suppliers",
                headers=["sup_id", "tier", "contact_email"],
                rows=[
                    ["SUP-1", "Preferred", "a@sup1.com"],
                    ["SUP-2", "Standard", "b@sup2.com"],
                    ["SUP-3", "Preferred", "c@sup3.com"],
                    ["SUP-4", "Trial", "d@sup4.com"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.MASTER_REFERENCE,
            expected_grain_keys=["sup_id"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("sup_id", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("tier", BusinessRole.CATEGORY),
                LabelledColumn("contact_email", BusinessRole.PII),
            ],
        ),
        LabelledTable(
            category="event",
            sheet=ParsedSheet(
                sheet_id="ev_events",
                source_file="eval.xlsx",
                sheet_name="App Events",
                headers=["evt_id", "occurred_at", "evt_type", "channel"],
                rows=[
                    ["E-001", "2026-02-01T10:00:00", "click", "web"],
                    ["E-002", "2026-02-01T10:05:00", "view", "mobile"],
                    ["E-003", "2026-02-01T10:10:00", "click", "web"],
                    ["E-004", "2026-02-01T10:15:00", "purchase", "mobile"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.EVENT_BASED,
            expected_grain_keys=["evt_id"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("evt_id", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("occurred_at", BusinessRole.TIMESTAMP),
                LabelledColumn("evt_type", BusinessRole.CATEGORY),
                LabelledColumn("channel", BusinessRole.CATEGORY),
            ],
        ),
        LabelledTable(
            category="snapshot",
            sheet=ParsedSheet(
                sheet_id="ev_snapshot",
                source_file="eval.xlsx",
                sheet_name="Daily Stock",
                headers=["snap_dt", "sku_code", "on_hand_qty"],
                rows=[
                    ["2026-03-01", "SKU-1", "120"],
                    ["2026-03-01", "SKU-2", "45"],
                    ["2026-03-02", "SKU-1", "110"],
                    ["2026-03-02", "SKU-2", "40"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.SNAPSHOT,
            expected_grain_keys=["snap_dt", "sku_code"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("snap_dt", BusinessRole.TIMESTAMP, "composite_key_part"),
                LabelledColumn("sku_code", BusinessRole.IDENTIFIER, "composite_key_part"),
                LabelledColumn("on_hand_qty", BusinessRole.MEASURE),
            ],
        ),
        LabelledTable(
            category="composite_keys",
            sheet=ParsedSheet(
                sheet_id="ev_ship_lines",
                source_file="eval.xlsx",
                sheet_name="Shipment Lines",
                headers=["awb_no", "leg", "weight", "dispatch_dt"],
                rows=[
                    ["AWB-10", "1", "12.5 kg", "2026-01-01"],
                    ["AWB-10", "2", "8.0 kg", "2026-01-02"],
                    ["AWB-11", "1", "5.2 kg", "2026-01-03"],
                    ["AWB-12", "1", "3.1 kg", "2026-01-04"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.TRANSACTIONAL,
            expected_grain_keys=["awb_no", "leg"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("awb_no", BusinessRole.IDENTIFIER, "composite_key_part"),
                LabelledColumn("leg", BusinessRole.IDENTIFIER, "composite_key_part"),
                LabelledColumn("weight", BusinessRole.MEASURE),
                LabelledColumn("dispatch_dt", BusinessRole.TIMESTAMP),
            ],
        ),
        LabelledTable(
            category="numeric_identifiers",
            sheet=ParsedSheet(
                sheet_id="ev_accounts",
                source_file="eval.xlsx",
                sheet_name="Accounts",
                headers=["acct_no", "acct_status", "balance"],
                rows=[
                    [1001, "Active", "$1,200.50"],
                    [1002, "Active", "$850.00"],
                    [1003, "Inactive", "$0.00"],
                    [1004, "Active", "$3,400.25"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.TRANSACTIONAL,
            expected_grain_keys=["acct_no"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("acct_no", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("acct_status", BusinessRole.STATUS),
                LabelledColumn("balance", BusinessRole.MEASURE),
            ],
        ),
        LabelledTable(
            category="ambiguous_columns",
            sheet=ParsedSheet(
                sheet_id="ev_opaque",
                source_file="eval.xlsx",
                sheet_name="Opaque",
                headers=["x1", "x2", "x3"],
                rows=[
                    ["X-01", "USD", "North"],
                    ["X-02", "Rs", "South"],
                    ["X-03", "INR", "North"],
                    ["X-04", "SGD", "South"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.MASTER_REFERENCE,
            expected_grain_keys=["x1"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("x1", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("x2", BusinessRole.CATEGORY),
                LabelledColumn("x3", BusinessRole.CATEGORY),
            ],
        ),
        LabelledTable(
            category="misleading_headers",
            sheet=ParsedSheet(
                sheet_id="ev_mislead",
                source_file="eval.xlsx",
                sheet_name="Misleading",
                headers=["row_id", "total_cost", "created_dt"],
                rows=[
                    ["M1", "2026-01-01", "10"],
                    ["M2", "2026-01-02", "25"],
                    ["M3", "2026-01-03", "14"],
                    ["M4", "2026-01-04", "30"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.TRANSACTIONAL,
            expected_grain_keys=["row_id"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("row_id", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("total_cost", BusinessRole.TIMESTAMP),
                LabelledColumn("created_dt", BusinessRole.MEASURE),
            ],
        ),
        LabelledTable(
            category="conflicting_relationships",
            sheet=ParsedSheet(
                sheet_id="ev_ledger_pct",
                source_file="eval.xlsx",
                sheet_name="Ledger Pct",
                headers=["row_id", "net_amt"],
                rows=[
                    ["L1", "15%"],
                    ["L2", "20%"],
                    ["L3", "10%"],
                    ["L4", "5%"],
                ],
                header_row_index=0,
            ),
            expected_kind=TableKind.MASTER_REFERENCE,
            expected_grain_keys=["row_id"],
            expected_unresolved=False,
            columns=[
                LabelledColumn("row_id", BusinessRole.IDENTIFIER, "primary_candidate"),
                LabelledColumn("net_amt", BusinessRole.DERIVED_METRIC),
            ],
        ),
        LabelledTable(
            category="insufficient_evidence",
            sheet=ParsedSheet(
                sheet_id="ev_unresolved",
                source_file="eval.xlsx",
                sheet_name="Scratch",
                headers=["col_1", "col_2"],
                rows=[["single row", None]],
                header_row_index=0,
            ),
            expected_kind=TableKind.UNKNOWN,
            expected_grain_keys=[],
            expected_unresolved=True,
            columns=[
                LabelledColumn("col_1", BusinessRole.UNKNOWN),
                LabelledColumn("col_2", BusinessRole.UNKNOWN),
            ],
        ),
    ]


async def evaluate_semantic_engine() -> dict[str, Any]:
    """Compute Phase 2.1 overall and per-category evaluation metrics."""
    dataset = _build_labelled_eval_dataset()
    ev = build_batch_evidence_profile([item.sheet for item in dataset])
    sem = await build_batch_semantic_understanding(ev, use_llm=False)
    tmap = {t.sheet_id: t for t in sem.tables}

    table_kind_correct = 0
    grain_correct = 0
    abstention_tp = 0
    abstention_expected = 0
    col_total = 0
    col_role_correct = 0
    key_role_correct = 0
    conf_correct: list[float] = []
    conf_wrong: list[float] = []
    wrong_high_conf = 0
    per_category: dict[str, dict[str, float]] = defaultdict(lambda: {"col_ok": 0, "col_total": 0, "grain_ok": 0})

    for item in dataset:
        pred_t = tmap[item.sheet.sheet_id]
        if pred_t.table_kind == item.expected_kind:
            table_kind_correct += 1
        if item.expected_unresolved:
            abstention_expected += 1
            if pred_t.inference.unresolved and pred_t.primary_grain.grain_description == "unresolved":
                abstention_tp += 1
                grain_correct += 1
                per_category[item.category]["grain_ok"] = 1.0
        elif set(pred_t.primary_grain.key_columns) == set(item.expected_grain_keys):
            grain_correct += 1
            per_category[item.category]["grain_ok"] = 1.0

        cmap = {c.column_name: c for c in pred_t.columns}
        for lc in item.columns:
            col_total += 1
            per_category[item.category]["col_total"] += 1
            pc = cmap[lc.column_name]
            is_right = pc.business_role == lc.expected_role
            if is_right:
                col_role_correct += 1
                per_category[item.category]["col_ok"] += 1
                conf_correct.append(pc.inference.calibrated_confidence)
            else:
                conf_wrong.append(pc.inference.calibrated_confidence)
                if pc.inference.calibrated_confidence >= 0.80 and not pc.inference.unresolved:
                    wrong_high_conf += 1
            if pc.key_participation == lc.expected_key_part:
                key_role_correct += 1

    n_tables = len(dataset)
    per_cat_acc = {
        cat: {
            "column_accuracy": round(v["col_ok"] / v["col_total"], 4),
            "grain_accuracy": v["grain_ok"],
        }
        for cat, v in per_category.items()
    }
    has_conflict_link = any(l.link_kind == "conflicting_interpretation" for l in sem.cross_table_links)

    return {
        "tables_evaluated": n_tables,
        "columns_evaluated": col_total,
        "table_purpose_accuracy": round(table_kind_correct / n_tables, 4),
        "column_semantic_accuracy": round(col_role_correct / col_total, 4),
        "grain_inference_accuracy": round(grain_correct / n_tables, 4),
        "key_role_accuracy": round(key_role_correct / col_total, 4),
        "mean_confidence_correct": round(sum(conf_correct) / len(conf_correct), 4) if conf_correct else 0.0,
        "mean_confidence_wrong": round(sum(conf_wrong) / len(conf_wrong), 4) if conf_wrong else 0.0,
        "abstention_quality": round(abstention_tp / abstention_expected, 4) if abstention_expected else 1.0,
        "incorrect_high_confidence_rate": round(wrong_high_conf / col_total, 4),
        "conflicting_relationship_detected": has_conflict_link,
        "per_category": per_cat_acc,
    }


@pytest.mark.asyncio
async def test_semantic_engine_evaluation_metrics():
    metrics = await evaluate_semantic_engine()
    assert metrics["table_purpose_accuracy"] >= 0.90
    assert metrics["column_semantic_accuracy"] >= 0.90
    assert metrics["grain_inference_accuracy"] >= 0.90
    assert metrics["key_role_accuracy"] >= 0.90
    assert metrics["abstention_quality"] == 1.0
    assert metrics["incorrect_high_confidence_rate"] <= 0.05
    assert metrics["conflicting_relationship_detected"] is True


if __name__ == "__main__":
    import json
    print(json.dumps(asyncio.run(evaluate_semantic_engine()), indent=2))
