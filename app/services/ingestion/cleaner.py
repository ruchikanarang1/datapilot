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
from app.services.ingestion.excel_parser import ParsedSheet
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


def clean_and_profile_sheet(
    sheet: ParsedSheet,
) -> tuple[pl.DataFrame, SheetProfile, dict[str, str]]:
    """Clean a ParsedSheet deterministically and emit a Zero-PII SheetProfile.

    Returns (cleaned_dataframe, redacted_profile, column_sql_types).
    """
    seen_names: set[str] = set()
    clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]

    # Normalize cell values column-wise
    col_data: dict[str, list[Any]] = {}
    col_types: dict[str, str] = {}
    col_notes: dict[str, list[str]] = {}

    for idx, (orig_name, col_name) in enumerate(zip(sheet.headers, clean_names)):
        raw_vals = [_normalize_cell(row[idx] if idx < len(row) else None) for row in sheet.rows]
        coerced_vals, sql_type, notes = _coerce_column(col_name, raw_vals)
        col_data[col_name] = coerced_vals
        col_types[col_name] = sql_type
        col_notes[col_name] = notes

    df = pl.DataFrame(col_data, strict=False)

    # Drop completely empty rows & exact duplicates
    before_dedup = df.height
    df = df.unique(maintain_order=True)
    duplicates_removed = before_dedup - df.height

    total_rows = df.height
    column_profiles: list[RedactedColumnProfile] = []
    candidate_keys: list[str] = []
    warnings: list[str] = []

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
    )
    return df, profile, col_types
