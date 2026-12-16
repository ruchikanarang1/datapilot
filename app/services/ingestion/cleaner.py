from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import polars as pl

from app.schemas.ingestion import (
    FunctionalDependency,
    PIICategory,
    RedactedColumnProfile,
    SheetProfile,
)
from app.services.ingestion.business_validator import validate_dataframe_business_rules
from app.services.ingestion.entity_resolution import resolve_duplicates
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.operators import (
    ProvenanceLog,
    TransformationRecord,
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
from app.services.ingestion.pii_guard import (
    detect_pii_category,
    infer_format_mask,
    redact_samples,
)

_NULL_TOKENS = frozenset(
    {"", "na", "n/a", "null", "none", "nan", "-", "--", "#n/a", "#value!", "#ref!", "#div/0!"}
)

_SQL_RESERVED = frozenset(
    {
        "select", "from", "where", "order", "group", "by", "table", "index",
        "user", "date", "time", "timestamp", "key", "value", "values", "limit",
        "offset", "join", "on", "as", "in", "is", "not", "null", "and", "or",
        "primary", "foreign", "default", "check", "constraint", "column",
    }
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
    "%d-%b-%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%b %d %Y",
    "%m-%d-%Y",
    "%d-%m-%Y",
)

_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%m/%d/%Y %H:%M:%S",
    "%Y-%m-%d %H:%M",
)

_EXCEL_EPOCH = datetime(1899, 12, 30)
_COERCION_THRESHOLD = 0.85


def sanitize_identifier(raw: str, existing: set[str] | None = None) -> str:
    """Convert an arbitrary Excel header into a safe snake_case SQL identifier."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", raw.strip()).strip("_").lower()
    if not cleaned:
        cleaned = "col"
    if cleaned[0].isdigit():
        cleaned = f"col_{cleaned}"
    if cleaned in _SQL_RESERVED:
        cleaned = f"{cleaned}_val"
    cleaned = cleaned[:58]

    if existing is not None:
        base = cleaned
        suffix = 1
        while cleaned in existing:
            cleaned = f"{base}_{suffix}"
            suffix += 1
        existing.add(cleaned)

    return cleaned


def _normalize_cell(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.lower() in _NULL_TOKENS:
            return None
        return stripped
    return val


def _try_parse_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("true", "yes", "y"):
        return True
    if s in ("false", "no", "n"):
        return False
    return None


def _try_parse_number(val: Any) -> tuple[Decimal | None, bool]:
    """Parse currency/accounting/percentage strings into Decimal; returns (value, is_int)."""
    if isinstance(val, bool):
        return None, False
    if isinstance(val, int):
        return Decimal(val), True
    if isinstance(val, float):
        if val != val:  # NaN
            return None, False
        dec = Decimal(str(val))
        return dec, dec == dec.to_integral_value()
    if isinstance(val, Decimal):
        return val, val == val.to_integral_value()

    s = str(val).strip()
    if not s:
        return None, False

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()

    is_percent = s.endswith("%")
    if is_percent:
        s = s[:-1].strip()

    s = re.sub(r"[$€£¥₹,\s]", "", s)
    if not s:
        return None, False

    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None, False

    if negative:
        dec = -dec
    if is_percent:
        dec = dec / Decimal(100)

    is_int = (not is_percent) and (dec == dec.to_integral_value()) and ("." not in s)
    return dec, is_int


def _try_parse_temporal(val: Any, *, allow_excel_serial: bool) -> tuple[date | datetime | None, bool]:
    """Return (parsed_date_or_datetime, is_timestamp)."""
    if isinstance(val, datetime):
        if val.hour == 0 and val.minute == 0 and val.second == 0:
            return val.date(), False
        return val, True
    if isinstance(val, date):
        return val, False

    if allow_excel_serial and isinstance(val, (int, float)) and 20000 <= float(val) <= 70000:
        dt = _EXCEL_EPOCH + timedelta(days=float(val))
        if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
            return dt.date(), False
        return dt, True

    s = str(val).strip()
    # Try ISO-8601 first (handles timezone offsets like +00:00 or Z)
    try:
        iso_dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if iso_dt.tzinfo is not None:
            iso_dt = iso_dt.replace(tzinfo=None)
        if iso_dt.hour == 0 and iso_dt.minute == 0 and iso_dt.second == 0 and "T" not in s and " " not in s:
            return iso_dt.date(), False
        return iso_dt, (iso_dt.hour != 0 or iso_dt.minute != 0 or iso_dt.second != 0)
    except ValueError:
        pass

    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(s, fmt), True
        except ValueError:
            continue
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date(), False
        except ValueError:
            continue
    return None, False


def _coerce_column(
    col_name: str,
    values: list[Any],
) -> tuple[list[Any], str, list[str]]:
    """Deterministically infer SQL type and coerce values when >= 85% match."""
    notes: list[str] = []
    non_null = [v for v in values if v is not None]
    if not non_null:
        return values, "TEXT", ["all_null_column"]

    sample_n = len(non_null)
    date_hint = any(k in col_name for k in ("date", "time", "created", "updated", "dob", "at"))

    # 1. Temporal check
    parsed_temporal = [_try_parse_temporal(v, allow_excel_serial=date_hint) for v in non_null]
    temporal_hits = sum(1 for dt, _ in parsed_temporal if dt is not None)
    if temporal_hits / sample_n >= _COERCION_THRESHOLD:
        has_time = any(is_ts for dt, is_ts in parsed_temporal if dt is not None)
        coerced = []
        dropped = 0
        for v in values:
            if v is None:
                coerced.append(None)
            else:
                dt, _ = _try_parse_temporal(v, allow_excel_serial=date_hint)
                if dt is None:
                    dropped += 1
                    coerced.append(None)
                elif has_time:
                    coerced.append(
                        dt if isinstance(dt, datetime) else datetime(dt.year, dt.month, dt.day)
                    )
                else:
                    coerced.append(dt.date() if isinstance(dt, datetime) else dt)
        if dropped:
            notes.append(f"coerced_to_temporal_with_{dropped}_outlier_nulls")
        return coerced, ("TIMESTAMP" if has_time else "DATE"), notes

    # 2. Boolean check
    bool_hits = sum(1 for v in non_null if _try_parse_bool(v) is not None)
    if bool_hits / sample_n >= _COERCION_THRESHOLD:
        coerced = [_try_parse_bool(v) if v is not None else None for v in values]
        return coerced, "BOOLEAN", notes

    # 3. Numeric check
    parsed_nums = [_try_parse_number(v) for v in non_null]
    num_hits = sum(1 for dec, _ in parsed_nums if dec is not None)
    if num_hits / sample_n >= _COERCION_THRESHOLD:
        all_int = all(is_int for dec, is_int in parsed_nums if dec is not None)
        coerced = []
        dropped = 0
        for v in values:
            if v is None:
                coerced.append(None)
            else:
                dec, _ = _try_parse_number(v)
                if dec is None:
                    dropped += 1
                    coerced.append(None)
                else:
                    coerced.append(int(dec) if all_int else float(dec))
        if dropped:
            notes.append(f"coerced_to_numeric_with_{dropped}_outlier_nulls")
        sql_type = "BIGINT" if all_int else "NUMERIC(18, 4)"
        return coerced, sql_type, notes

    # 4. Fallback TEXT
    coerced = [str(v) if v is not None else None for v in values]
    if 0.40 <= (num_hits / sample_n) < _COERCION_THRESHOLD:
        notes.append(f"mixed_numeric_text_retained_as_text ({round(num_hits / sample_n * 100)}%)")
    return coerced, "TEXT", notes


def _detect_functional_dependencies(
    df: pl.DataFrame,
    columns: list[RedactedColumnProfile],
) -> list[FunctionalDependency]:
    """Find deterministic determinant -> dependent pairs for dimension normalization."""
    if df.height < 5:
        return []

    deps: list[FunctionalDependency] = []
    text_or_id_cols = [
        c.column_name
        for c in columns
        if not c.is_candidate_key
        and not c.is_constant
        and c.null_pct < 0.2
        and 2 <= c.distinct_count <= max(2, int(df.height * 0.75))
        and (
            c.column_name.endswith("_id")
            or c.column_name.endswith("_code")
            or c.column_name.endswith("_sku")
            or c.column_name.endswith("_key")
            or c.inferred_sql_type in ("TEXT", "BIGINT")
        )
    ]

    candidate_dependents = [
        c.column_name
        for c in columns
        if not c.is_constant and c.null_pct < 0.5
    ]

    for det in text_or_id_cols[:6]:
        det_non_null = df.filter(pl.col(det).is_not_null())
        if det_non_null.height < 5:
            continue
        found_dependents: list[str] = []
        min_conf = 1.0
        for target in candidate_dependents:
            if target == det:
                continue
            # Check if each determinant value maps to a single distinct target value.
            grouped = (
                det_non_null.group_by(det)
                .agg(pl.col(target).n_unique().alias("n_uniq"))
            )
            single_valued = grouped.filter(pl.col("n_uniq") <= 1).height
            conf = single_valued / max(1, grouped.height)
            if conf >= 0.98:
                found_dependents.append(target)
                min_conf = min(min_conf, conf)

        if found_dependents:
            deps.append(
                FunctionalDependency(
                    determinant=det,
                    dependents=found_dependents,
                    confidence=round(min_conf, 3),
                )
            )
    return deps


def _detect_categorical_domain(col_name: str) -> str | None:
    if col_name in ("country", "country_code", "market_country"):
        return "country"
    if col_name in ("city", "city_name"):
        return "city"
    if col_name in ("channel", "sales_channel", "marketing_channel"):
        return "channel"
    if col_name in ("status", "order_status", "resolution", "return_status"):
        return "status"
    if col_name in ("category", "product_category", "market", "segment", "customer_segment"):
        return "category"
    return None


def _is_identifier_col(col_name: str) -> bool:
    return (
        col_name.endswith(("_id", "_sku", "_code", "_ref"))
        or col_name in ("sku", "sku_product", "order_id", "customer_id", "product_id")
    )


def _is_boolean_col(col_name: str, values: list[Any]) -> bool:
    if col_name in ("active", "is_active", "is_paid", "enabled"):
        return True
    non_null = [v for v in values if v is not None]
    if not non_null:
        return False
    hits = sum(1 for v in non_null if _try_parse_bool(v) is not None)
    return (hits / len(non_null)) >= _COERCION_THRESHOLD


def clean_and_profile_sheet(
    sheet: ParsedSheet,
) -> tuple[pl.DataFrame, SheetProfile, dict[str, str]]:
    """Clean a ParsedSheet deterministically (Raw -> Standardized -> Validated) and emit a Zero-PII SheetProfile."""
    seen_names: set[str] = set()
    clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]

    col_data: dict[str, list[Any]] = {}
    col_types: dict[str, str] = {}
    col_notes: dict[str, list[str]] = {}
    provenance = ProvenanceLog()
    operator_warnings: list[str] = []

    raw_columns: dict[str, list[Any]] = {
        col_name: [_normalize_cell(row[idx] if idx < len(row) else None) for row in sheet.rows]
        for idx, col_name in enumerate(clean_names)
    }

    for col_name in clean_names:
        raw_vals = raw_columns[col_name]

        # 1. Identifier normalization (preserves leading zeros & canonical separator)
        if _is_identifier_col(col_name):
            pref_sep = infer_preferred_separator(raw_vals)
            out_vals: list[Any] = []
            norm_count = 0
            for r_idx, v in enumerate(raw_vals):
                canon, status, rule = normalize_identifier(v, preferred_separator=pref_sep)
                out_vals.append(canon)
                if status == ValidationStatus.AUTO_NORMALIZED:
                    norm_count += 1
                    provenance.add(
                        TransformationRecord(
                            sheet_name=sheet.sheet_name,
                            column_name=col_name,
                            row_index=r_idx,
                            original_value=v,
                            standardized_value=canon,
                            rule_applied=rule,
                            status=status,
                        )
                    )
            col_data[col_name] = out_vals
            col_types[col_name] = "TEXT"
            col_notes[col_name] = [f"identifier_normalized_{norm_count}_cells"] if norm_count else []
            continue

        # 2. Currency normalization
        if col_name in ("currency", "curr", "refund_currency", "order_currency"):
            out_vals = []
            ambig = 0
            for r_idx, v in enumerate(raw_vals):
                canon, status, rule = normalize_currency_code(v)
                out_vals.append(canon)
                if status == ValidationStatus.REQUIRES_REVIEW:
                    ambig += 1
                    provenance.add(
                        TransformationRecord(
                            sheet_name=sheet.sheet_name,
                            column_name=col_name,
                            row_index=r_idx,
                            original_value=v,
                            standardized_value=canon,
                            rule_applied=rule,
                            status=status,
                            requires_review=True,
                        )
                    )
            if ambig:
                operator_warnings.append(f"Column '{col_name}' has {ambig} ambiguous currency value(s) (e.g. 'Rs') requiring review.")
            col_data[col_name] = out_vals
            col_types[col_name] = "TEXT"
            col_notes[col_name] = ["currency_iso_normalized"]
            continue

        # 3. Discount / percentage ratio normalization
        if col_name in ("discount", "discount_pct", "discount_rate"):
            out_vals = []
            ambig = 0
            for r_idx, v in enumerate(raw_vals):
                ratio, status, rule = parse_discount(v)
                out_vals.append(ratio)
                if status in (ValidationStatus.REQUIRES_REVIEW, ValidationStatus.INVALID):
                    ambig += 1
                    provenance.add(
                        TransformationRecord(
                            sheet_name=sheet.sheet_name,
                            column_name=col_name,
                            row_index=r_idx,
                            original_value=v,
                            standardized_value=ratio,
                            rule_applied=rule,
                            status=status,
                            requires_review=True,
                        )
                    )
            if ambig:
                operator_warnings.append(f"Column '{col_name}' has {ambig} ambiguous/out-of-range discount value(s).")
            col_data[col_name] = out_vals
            col_types[col_name] = "NUMERIC(18, 4)"
            col_notes[col_name] = ["discount_ratio_normalized"]
            continue

        # 4. Measurement weight + unit reconciliation
        if col_name in ("weight", "product_weight"):
            unit_col_vals = raw_columns.get("weight_unit") or [None] * len(raw_vals)
            out_vals = []
            conflicts = 0
            for r_idx, (v, u) in enumerate(zip(raw_vals, unit_col_vals)):
                kg_val, _, status, rule = parse_weight_measurement(v, u)
                out_vals.append(kg_val)
                if v is not None and (str(v) != str(kg_val) or status != ValidationStatus.VALID):
                    provenance.record(col_name, r_idx, v, kg_val, status, rule)
                if status == ValidationStatus.REQUIRES_REVIEW:
                    conflicts += 1
            if conflicts:
                operator_warnings.append(f"Column '{col_name}' has {conflicts} unit conflict(s) requiring review.")
            col_data[col_name] = out_vals
            col_types[col_name] = "NUMERIC(18, 4)"
            col_notes[col_name] = ["weight_converted_to_kg"]
            continue

        # 5. Strict Boolean normalization (Active/Yes/No/1.0 -> True/False, never 1.0/0.0)
        if _is_boolean_col(col_name, raw_vals):
            out_vals = []
            unknowns = 0
            for r_idx, v in enumerate(raw_vals):
                b_val, status, rule = normalize_boolean(v)
                out_vals.append(b_val)
                if v is not None and (str(v) != str(b_val) or status != ValidationStatus.VALID):
                    provenance.record(col_name, r_idx, v, b_val, status, rule)
                if status == ValidationStatus.REQUIRES_REVIEW:
                    unknowns += 1
            if unknowns:
                operator_warnings.append(f"Boolean column '{col_name}' has {unknowns} unknown token(s) retained as NULL.")
            col_data[col_name] = out_vals
            col_types[col_name] = "BOOLEAN"
            col_notes[col_name] = ["boolean_normalized"]
            continue

        # 6. Monthly / reporting period normalization
        if col_name in ("month", "period", "reporting_month"):
            out_vals = []
            for r_idx, v in enumerate(raw_vals):
                dt, _, status, rule = parse_period_or_date(v)
                out_vals.append(dt)
                if v is not None and (str(v) != str(dt) or status != ValidationStatus.VALID):
                    provenance.record(col_name, r_idx, v, dt, status, rule)
            col_data[col_name] = out_vals
            col_types[col_name] = "DATE"
            col_notes[col_name] = ["monthly_period_normalized_to_month_start"]
            continue

        # 7. Categorical dictionary normalization
        cat_domain = _detect_categorical_domain(col_name)
        if cat_domain is not None:
            out_vals = []
            for r_idx, v in enumerate(raw_vals):
                canon, status, rule = normalize_categorical(v, domain=cat_domain)
                out_vals.append(canon)
                if v is not None and (str(v) != str(canon) or status != ValidationStatus.VALID):
                    provenance.record(col_name, r_idx, v, canon, status, rule)
            col_data[col_name] = out_vals
            col_types[col_name] = "TEXT"
            col_notes[col_name] = [f"categorical_{cat_domain}_normalized"]
            continue

        # 8. General deterministic coercion (Temporal / Numeric / Text)
        coerced_vals, sql_type, notes = _coerce_column(col_name, raw_vals)
        for r_idx, (rv, cv) in enumerate(zip(raw_vals, coerced_vals)):
            if rv is not None and str(rv) != str(cv):
                provenance.record(col_name, r_idx, rv, cv, ValidationStatus.AUTO_NORMALIZED, f"coerced_{sql_type.lower()}")
        col_data[col_name] = coerced_vals
        col_types[col_name] = sql_type
        col_notes[col_name] = notes

    df = pl.DataFrame(col_data, strict=False)

    # Milestone 2: Two-stage duplicate & entity resolution (only use near-unique key, never repeating FK)
    biz_key = next(
        (
            c
            for c in clean_names
            if _is_identifier_col(c) and df[c].drop_nulls().n_unique() >= max(1, int(df.height * 0.9))
        ),
        None,
    )
    dup_result = resolve_duplicates(df, business_key=biz_key)
    df = dup_result.dataframe
    duplicates_removed = dup_result.exact_duplicates_removed
    operator_warnings.extend(dup_result.warnings)

    # Milestone 3: Business-rule validation (Financial, Marketing, Geo)
    biz_val = validate_dataframe_business_rules(df, sheet.sheet_name)
    operator_warnings.extend(biz_val.warnings)

    total_rows = df.height
    column_profiles: list[RedactedColumnProfile] = []
    candidate_keys: list[str] = []
    warnings: list[str] = list(dict.fromkeys(operator_warnings))

    for orig_name, col_name in zip(sheet.headers, clean_names):
        series = df[col_name]
        null_count = int(series.null_count())
        null_pct = round(null_count / total_rows, 4) if total_rows else 1.0
        non_null_series = series.drop_nulls()
        distinct_count = int(non_null_series.n_unique())
        cardinality_ratio = round(distinct_count / total_rows, 4) if total_rows else 0.0
        is_candidate_key = total_rows > 0 and null_count == 0 and distinct_count == total_rows
        is_constant = distinct_count <= 1

        if is_candidate_key:
            candidate_keys.append(col_name)
        if null_pct > 0.95:
            warnings.append(f"Column '{col_name}' is {round(null_pct * 100, 1)}% null.")

        sample_list = non_null_series.head(50).to_list()
        pii_cat = detect_pii_category(col_name, sample_list)
        is_pii = pii_cat != PIICategory.NONE

        min_val = None
        max_val = None
        if not is_pii and non_null_series.len() > 0 and col_types[col_name] in (
            "BIGINT", "NUMERIC(18, 4)", "DATE", "TIMESTAMP"
        ):
            min_val = str(non_null_series.min())
            max_val = str(non_null_series.max())

        column_profiles.append(
            RedactedColumnProfile(
                column_name=col_name,
                original_name=orig_name,
                inferred_sql_type=col_types[col_name],
                total_count=total_rows,
                null_count=null_count,
                null_pct=null_pct,
                distinct_count=distinct_count,
                cardinality_ratio=cardinality_ratio,
                is_candidate_key=is_candidate_key,
                is_constant=is_constant,
                pii_category=pii_cat,
                is_pii=is_pii,
                min_value=min_val,
                max_value=max_val,
                sample_values_redacted=redact_samples(sample_list, pii_cat),
                format_mask=None if is_pii else infer_format_mask(sample_list, col_types[col_name]),
                cleaning_notes=col_notes[col_name],
            )
        )

    func_deps = _detect_functional_dependencies(df, column_profiles)

    profile = SheetProfile(
        sheet_id=sheet.sheet_id,
        source_file=sheet.source_file,
        sheet_name=sheet.sheet_name,
        row_count=total_rows,
        column_count=len(clean_names),
        header_row_index=sheet.header_row_index,
        duplicate_rows_removed=duplicates_removed,
        footer_rows_stripped=sheet.footer_rows_stripped,
        columns=column_profiles,
        candidate_keys=candidate_keys,
        functional_dependencies=func_deps,
        warnings=warnings,
        provenance_summary=provenance.summary(),
    )
    return df, profile, col_types
