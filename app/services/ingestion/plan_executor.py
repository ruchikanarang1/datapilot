from __future__ import annotations

from datetime import date, datetime
from typing import Any

import polars as pl
import structlog

from app.schemas.cleaning_plan import (
    BatchEvidenceProfile,
    CleaningPlan,
    ColumnCleaningDecision,
    CrossTableRuleType,
    SemanticRole,
    TableCleaningDecision,
)
from app.schemas.ingestion import (
    FunctionalDependency,
    PIICategory,
    RedactedColumnProfile,
    SheetProfile,
)
from app.services.ingestion.cleaner import sanitize_identifier
from app.services.ingestion.evidence_profiler import _normalize_raw_token, _scrub_inline_pii
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.operator_registry import default_operator_registry
from app.services.ingestion.operators.provenance import ProvenanceLog, ValidationStatus
from app.services.ingestion.pii_guard import detect_pii_category, infer_format_mask, redact_samples

logger = structlog.get_logger(__name__)


def _infer_sql_type_from_values(values: list[Any], operator_name: str | None) -> str:
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "TEXT"
    if operator_name == "normalize_boolean" or all(isinstance(v, bool) for v in non_null):
        return "BOOLEAN"
    if operator_name == "parse_temporal_or_period":
        if any(isinstance(v, datetime) for v in non_null):
            return "TIMESTAMP"
        if all(isinstance(v, date) for v in non_null):
            return "DATE"
        return "TEXT"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "BIGINT"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
        if all(float(v).is_integer() for v in non_null):
            return "BIGINT"
        return "DOUBLE PRECISION"
    return "TEXT"


def _apply_table_dedup(
    df: pl.DataFrame,
    tdec: TableCleaningDecision | None,
    warnings: list[str],
    provenance: ProvenanceLog,
    sheet_name: str,
) -> tuple[pl.DataFrame, int]:
    """Deduplicate exact rows and detect conflicts using the planned business key(s) (never guessed)."""
    before = df.height
    df = df.unique(maintain_order=True)
    dupes_removed = before - df.height
    if dupes_removed:
        provenance.record(
            column="__table__",
            row_index=None,
            raw_value=f"{before} rows",
            cleaned_value=f"{df.height} rows",
            status=ValidationStatus.AUTO_NORMALIZED,
            rule="exact_row_deduplication",
        )

    if tdec and tdec.business_key_columns:
        valid_bk = [c for c in tdec.business_key_columns if c in df.columns]
        if valid_bk:
            non_null_bk = df.filter(pl.all_horizontal([pl.col(c).is_not_null() for c in valid_bk]))
            if non_null_bk.height > 0:
                key_counts = non_null_bk.group_by(valid_bk).len().filter(pl.col("len") > 1)
                if key_counts.height > 0:
                    warnings.append(
                        f"[{sheet_name}] {key_counts.height} conflicting duplicate business key(s) "
                        f"on ({', '.join(valid_bk)}) — retained for review per policy '{tdec.deduplication_policy}'."
                    )
                    provenance.record(
                        column=",".join(valid_bk),
                        row_index=None,
                        raw_value=f"{key_counts.height} duplicate key groups",
                        cleaned_value="retained_for_review",
                        status=ValidationStatus.REQUIRES_REVIEW,
                        rule="conflicting_business_key_detected",
                    )

    return df, dupes_removed


def execute_cleaning_plan(
    sheets: list[ParsedSheet],
    evidence: BatchEvidenceProfile,
    plan: CleaningPlan,
) -> tuple[
    dict[str, pl.DataFrame],
    list[SheetProfile],
    dict[str, dict[str, str]],
    dict[str, ProvenanceLog],
    list[str],
]:
    """Execute a validated CleaningPlan via OperatorRegistry with full ProvenanceLog tracking."""
    errors = default_operator_registry.validate_plan(plan, evidence)
    if errors:
        raise ValueError(f"Invalid CleaningPlan cannot be executed: {errors}")

    col_dec_map: dict[tuple[str, str], ColumnCleaningDecision] = {
        (d.sheet_id, d.column_name): d for d in plan.column_decisions
    }
    table_dec_map: dict[str, TableCleaningDecision] = {
        td.sheet_id: td for td in plan.table_decisions
    }
    sheet_ev_map = {s.sheet_id: s for s in evidence.sheets}

    dataframes: dict[str, pl.DataFrame] = {}
    sheet_profiles: list[SheetProfile] = []
    col_types_by_sheet: dict[str, dict[str, str]] = {}
    provenance_by_sheet: dict[str, ProvenanceLog] = {}
    post_warnings: list[str] = []

    for sheet in sheets:
        provenance = ProvenanceLog()
        warnings: list[str] = []
        seen_names: set[str] = set()
        clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]
        col_idx_map = {c: i for i, c in enumerate(clean_names)}
        sev = sheet_ev_map.get(sheet.sheet_id)
        sev_cols = {c.column_name: c for c in sev.columns} if sev else {}

        # Extract normalized raw tokens per column (never mutates ParsedSheet)
        raw_cols: dict[str, list[Any]] = {
            col_name: [
                _normalize_raw_token(row[idx] if idx < len(row) else None)
                for row in sheet.rows
            ]
            for col_name, idx in col_idx_map.items()
        }

        cleaned_cols: dict[str, list[Any]] = {}
        col_types: dict[str, str] = {}
        col_notes: dict[str, list[str]] = {}

        for raw_header, col_name in zip(sheet.headers, clean_names):
            raw_vals = raw_cols[col_name]
            dec = col_dec_map.get((sheet.sheet_id, col_name))
            op_name = dec.selected_operator if dec else None
            params = dict(dec.parameters) if dec else {}

            if op_name is None:
                cleaned_vals = list(raw_vals)
                if dec and dec.abstain_or_review:
                    provenance.record(
                        column=col_name,
                        row_index=None,
                        raw_value="abstained",
                        cleaned_value="retained_raw",
                        status=ValidationStatus.REQUIRES_REVIEW,
                        rule=dec.review_reason or "planner_abstained",
                    )
                cleaned_cols[col_name] = cleaned_vals
                col_types[col_name] = _infer_sql_type_from_values(cleaned_vals, None)
                col_notes[col_name] = [
                    f"role={dec.semantic_role.value if dec else 'unknown'}",
                    "operator=noop_retain_raw",
                ]
                continue

            sep_unit_col = params.get("separate_unit_column")
            extra_inputs = (
                {"separate_unit": raw_cols[sep_unit_col]}
                if op_name == "parse_measurement_with_unit" and sep_unit_col in raw_cols
                else None
            )
            cleaned_vals, extra_units, events, review_flags = default_operator_registry.execute_column(
                op_name, raw_vals, params, extra_inputs=extra_inputs
            )
            sev_col = sev_cols.get(col_name)
            col_is_pii = bool(sev_col and sev_col.is_pii) or (
                dec is not None and dec.semantic_role == SemanticRole.PII
            )
            pii_tag = (
                f"[REDACTED:{sev_col.pii_category.value.upper()}]"
                if sev_col and sev_col.is_pii
                else "[REDACTED:PII]"
            )
            for r_idx, rv, new_val, status, rule in events:
                safe_raw = pii_tag if col_is_pii else (_scrub_inline_pii(str(rv))[0] if isinstance(rv, str) else rv)
                safe_new = pii_tag if col_is_pii else (_scrub_inline_pii(str(new_val))[0] if isinstance(new_val, str) else new_val)
                provenance.record(
                    column=col_name,
                    row_index=r_idx,
                    raw_value=safe_raw,
                    cleaned_value=safe_new,
                    status=status,
                    rule=rule,
                    sheet_name=sheet.sheet_name,
                )

            cleaned_cols[col_name] = cleaned_vals
            col_types[col_name] = _infer_sql_type_from_values(cleaned_vals, op_name)
            col_notes[col_name] = [
                f"role={dec.semantic_role.value if dec else 'unknown'}",
                f"operator={op_name}",
            ]
            if review_flags > 0:
                warnings.append(
                    f"[{sheet.sheet_name}.{col_name}] {review_flags} value(s) flagged for review by '{op_name}'."
                )

            if op_name == "parse_measurement_with_unit" and any(u is not None for u in extra_units):
                unit_col_name = f"{col_name}_unit"
                if unit_col_name not in cleaned_cols:
                    cleaned_cols[unit_col_name] = extra_units
                    col_types[unit_col_name] = "TEXT"
                    col_notes[unit_col_name] = ["derived_unit_column"]

        # Build Polars DataFrame safely (string-coerced if mixed types remain)
        df_cols: dict[str, pl.Series] = {}
        for cname, vals in cleaned_cols.items():
            try:
                df_cols[cname] = pl.Series(name=cname, values=vals, strict=False)
            except Exception:
                df_cols[cname] = pl.Series(
                    name=cname,
                    values=[str(v) if v is not None else None for v in vals],
                    strict=False,
                )
                col_types[cname] = "TEXT"

        df = pl.DataFrame(df_cols)
        df, dupes_removed = _apply_table_dedup(
            df, table_dec_map.get(sheet.sheet_id), warnings, provenance, sheet.sheet_name
        )

        # Build Zero-PII RedactedColumnProfile list
        col_profiles: list[RedactedColumnProfile] = []
        candidate_keys: list[str] = []
        for raw_header, col_name in zip(sheet.headers, clean_names):
            if col_name not in df.columns:
                continue
            series = df[col_name]
            total = df.height
            null_cnt = int(series.null_count())
            non_null_vals = series.drop_nulls().to_list()
            distinct_cnt = int(series.drop_nulls().n_unique())
            is_ck = total > 0 and null_cnt == 0 and distinct_cnt == total
            if is_ck:
                candidate_keys.append(col_name)

            sev_col = sev_cols.get(col_name)
            pii_cat = sev_col.pii_category if sev_col else detect_pii_category(col_name, non_null_vals)
            is_pii = pii_cat != PIICategory.NONE

            if is_pii:
                samples = [f"[REDACTED:{pii_cat.value.upper()}]"]
                min_v, max_v = None, None
            else:
                raw_samples = redact_samples(non_null_vals, PIICategory.NONE, limit=5)
                samples = [_scrub_inline_pii(s)[0] for s in raw_samples]
                str_vals = [str(v) for v in non_null_vals]
                min_v = _scrub_inline_pii(min(str_vals))[0][:48] if str_vals else None
                max_v = _scrub_inline_pii(max(str_vals))[0][:48] if str_vals else None

            col_profiles.append(
                RedactedColumnProfile(
                    column_name=col_name,
                    original_name=raw_header,
                    inferred_sql_type=col_types[col_name],
                    total_count=total,
                    null_count=null_cnt,
                    null_pct=round(null_cnt / total, 4) if total else 1.0,
                    distinct_count=distinct_cnt,
                    cardinality_ratio=round(distinct_cnt / total, 4) if total else 0.0,
                    is_candidate_key=is_ck,
                    is_constant=distinct_cnt <= 1,
                    pii_category=pii_cat,
                    is_pii=is_pii,
                    min_value=min_v,
                    max_value=max_v,
                    sample_values_redacted=samples,
                    format_mask=infer_format_mask(non_null_vals, col_types[col_name]),
                    cleaning_notes=col_notes.get(col_name, []),
                )
            )

        fds = [
            FunctionalDependency(
                determinant=fd.determinant_columns[0],
                dependents=fd.dependent_columns,
                confidence=fd.confidence,
            )
            for fd in (sev.functional_dependencies if sev else [])
            if len(fd.determinant_columns) == 1
        ]

        dataframes[sheet.sheet_id] = df
        col_types_by_sheet[sheet.sheet_id] = col_types
        provenance_by_sheet[sheet.sheet_id] = provenance
        post_warnings.extend(warnings)

        sheet_profiles.append(
            SheetProfile(
                sheet_id=sheet.sheet_id,
                source_file=sheet.source_file,
                sheet_name=sheet.sheet_name,
                row_count=df.height,
                column_count=df.width,
                header_row_index=sheet.header_row_index,
                duplicate_rows_removed=dupes_removed,
                footer_rows_stripped=sheet.footer_rows_stripped,
                columns=col_profiles,
                candidate_keys=candidate_keys,
                functional_dependencies=fds,
                warnings=warnings,
                provenance_summary=provenance.summary(),
                provenance_records=[r.model_dump(mode="json") for r in provenance.records],
            )
        )

    # Post-cleaning Cross-Table Referential Integrity Validation
    for rule in plan.cross_table_rules:
        if rule.rule_type != CrossTableRuleType.FK_REFERENCE or rule.target_sheet is None:
            continue
        src_df = dataframes.get(rule.source_sheet)
        tgt_df = dataframes.get(rule.target_sheet)
        if src_df is None or tgt_df is None:
            continue
        for src_col, tgt_col in zip(rule.source_columns, rule.target_columns):
            if src_col not in src_df.columns or tgt_col not in tgt_df.columns:
                continue
            src_vals = {str(v).strip() for v in src_df[src_col].drop_nulls().to_list()}
            tgt_vals = {str(v).strip() for v in tgt_df[tgt_col].drop_nulls().to_list()}
            orphans = src_vals - tgt_vals
            if orphans:
                post_warnings.append(
                    f"Referential integrity check: {len(orphans)} orphan key(s) in "
                    f"{rule.source_sheet}.{src_col} missing from {rule.target_sheet}.{tgt_col}."
                )

    return dataframes, sheet_profiles, col_types_by_sheet, provenance_by_sheet, post_warnings
