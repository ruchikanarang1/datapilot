from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime
from itertools import combinations
from typing import Any, Sequence

import polars as pl

from app.schemas.canonical_table import TabularSource

from app.schemas.cleaning_plan import (
    BatchEvidenceProfile,
    ColumnEvidenceProfile,
    CompositeCandidateKey,
    ContradictionFlag,
    ContradictionSeverity,
    CrossSheetOverlapEvidence,
    MeasuredFunctionalDependency,
    NumericDistributionEvidence,
    SearchCoverageMetadata,
    SheetEvidenceProfile,
    ValuePatternHit,
)
from app.schemas.ingestion import PIICategory
from app.services.ingestion.cleaner import sanitize_identifier
from app.services.ingestion.pii_guard import detect_pii_category

_NULL_TOKENS = frozenset(
    {"", "na", "n/a", "null", "none", "nan", "-", "--", "#n/a", "#value!", "#ref!", "#div/0!"}
)

_ISO_4217_REF = frozenset(
    {"USD", "INR", "SGD", "MYR", "EUR", "GBP", "AUD", "CAD", "JPY", "CHF", "CNY", "AED"}
)

# Value-level patterns (100% independent of column names)
_VALUE_REGEXES: list[tuple[str, re.Pattern[str]]] = [
    ("identifier_prefix_digits", re.compile(r"^[A-Za-z]{1,6}[\s_-]?\d{2,10}$")),
    ("currency_symbol_amount", re.compile(r"^\s*\(?[$€£¥₹]\s*[\d,]+(?:\.\d+)?\)?\s*$")),
    ("three_letter_token_candidate", re.compile(r"^[A-Za-z]{3}$")),
    ("percent_suffix", re.compile(r"^\s*[-+]?\d+(?:[.,]\d+)?\s*%\s*$")),
    ("accounting_negative", re.compile(r"^\s*\(\s*[$€£¥₹]?\s*[\d,.]+\s*\)\s*$")),
    ("number_with_trailing_unit", re.compile(r"^\s*[-+]?\d+(?:[.,]\d+)?\s*([^\d\s%,.()]{1,10})\s*$")),
    ("temporal_iso", re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?.*)?$")),
    ("temporal_slash_date", re.compile(r"^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}$")),
    ("temporal_text_month_date", re.compile(r"^\d{1,2}[\s-][A-Za-z]{3,9}[\s-]\d{2,4}$")),
    ("temporal_monthly_period", re.compile(r"^(?:[A-Za-z]{3,9}[\s/-]\d{4}|\d{4}[/-]\d{1,2})$")),
    ("boolean_token", re.compile(r"^(?:true|false|yes|no|y|n|active|inactive)$", re.I)),
    ("numeric_plain", re.compile(r"^\s*[-+]?[\d,]+(?:\.\d+)?\s*$")),
]

_DOT_DECIMAL_RE = re.compile(r"^\s*[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d+\s*$")
_COMMA_DECIMAL_RE = re.compile(r"^\s*[-+]?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{1,2}\s*$")

# Cell-level free-text PII patterns (applied to ALL rows, even in 'notes' columns)
_INLINE_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("[REDACTED:EMAIL]", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("[REDACTED:SSN]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("[REDACTED:CARD]", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
    ("[REDACTED:PHONE]", re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")),
    ("[REDACTED:SECRET]", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b")),
]


def _normalize_raw_token(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        return None if s.lower() in _NULL_TOKENS else s
    return val


def _scrub_inline_pii(text: str) -> tuple[str, int]:
    redactions = 0
    out = text
    for token, pattern in _INLINE_PII_PATTERNS:
        out, cnt = pattern.subn(token, out)
        redactions += cnt
    return out, redactions


def _extract_numeric_dot(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return None if val != val else float(val)
    s = str(val).strip()
    if _COMMA_DECIMAL_RE.match(s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _compute_numeric_distribution(non_null: list[Any]) -> NumericDistributionEvidence | None:
    nums: list[float] = []
    dot_cnt = 0
    comma_cnt = 0
    for v in non_null:
        s = str(v).strip()
        if _DOT_DECIMAL_RE.match(s):
            dot_cnt += 1
        elif _COMMA_DECIMAL_RE.match(s):
            comma_cnt += 1
        n = _extract_numeric_dot(v)
        if n is not None:
            nums.append(n)

    if len(nums) < 2:
        return None

    sorted_n = sorted(nums)
    n = len(sorted_n)
    p25 = sorted_n[int(0.25 * (n - 1))]
    med = sorted_n[int(0.50 * (n - 1))]
    p75 = sorted_n[int(0.75 * (n - 1))]
    iqr = p75 - p25
    low_fence = p25 - 1.5 * iqr
    high_fence = p75 + 1.5 * iqr
    outliers = sum(1 for x in sorted_n if x < low_fence or x > high_fence)

    return NumericDistributionEvidence(
        min_value=sorted_n[0],
        p25=p25,
        median=med,
        p75=p75,
        max_value=sorted_n[-1],
        iqr_outlier_count=outliers,
        locale_dot_decimal_count=dot_cnt,
        locale_comma_decimal_count=comma_cnt,
    )


def _detect_contradictions(
    non_null: list[Any],
    pattern_map: dict[str, float],
    distinct_raw: list[str],
    num_dist: NumericDistributionEvidence | None,
) -> list[ContradictionFlag]:
    flags: list[ContradictionFlag] = []
    if not non_null:
        return flags

    num_ratio = pattern_map.get("numeric_plain", 0.0)
    if 0.25 <= num_ratio < 0.85:
        flags.append(
            ContradictionFlag(
                code="mixed_numeric_and_text",
                description=f"Only {round(num_ratio * 100)}% of non-null values are plain numeric.",
                severity=ContradictionSeverity.WARNING,
            )
        )

    unit_ratio = pattern_map.get("number_with_trailing_unit", 0.0)
    if 0.15 <= unit_ratio < 0.90 and num_ratio > 0.10:
        flags.append(
            ContradictionFlag(
                code="mixed_embedded_units_and_bare_numbers",
                description="Column mixes values with embedded units and bare numbers without units.",
                severity=ContradictionSeverity.WARNING,
            )
        )

    pct_ratio = pattern_map.get("percent_suffix", 0.0)
    if pct_ratio > 0.05 and num_ratio > 0.05:
        flags.append(
            ContradictionFlag(
                code="mixed_percent_and_numeric",
                description="Column mixes '%' strings with plain numbers (check 0-1 ratio vs 0-100 scale).",
                severity=ContradictionSeverity.WARNING,
            )
        )

    if num_dist and num_dist.locale_dot_decimal_count > 0 and num_dist.locale_comma_decimal_count > 0:
        flags.append(
            ContradictionFlag(
                code="competing_numeric_locales",
                description=(
                    f"Observed both dot-decimal ({num_dist.locale_dot_decimal_count}) and "
                    f"comma-decimal ({num_dist.locale_comma_decimal_count}) formats."
                ),
                severity=ContradictionSeverity.HIGH,
            )
        )

    slash_regex = _VALUE_REGEXES[7][1]
    slash_vals = [str(v).strip() for v in non_null if slash_regex.match(str(v).strip())]
    if slash_vals:
        ambig = 0
        for sv in slash_vals:
            parts = re.split(r"[/-]", sv)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                if int(parts[0]) <= 12 and int(parts[1]) <= 12 and parts[0] != parts[1]:
                    ambig += 1
        if ambig > 0:
            flags.append(
                ContradictionFlag(
                    code="ambiguous_day_month_dates",
                    description=f"{ambig} slash/dash date(s) have both first and second components <= 12.",
                    severity=ContradictionSeverity.WARNING,
                )
            )

    lower_set = {d.lower() for d in distinct_raw}
    if len(lower_set) < len(distinct_raw):
        flags.append(
            ContradictionFlag(
                code="case_variants_present",
                description=f"{len(distinct_raw)} raw distinct values collapse to {len(lower_set)} when case-folded.",
                severity=ContradictionSeverity.INFO,
            )
        )

    return flags


def profile_sheet_evidence(sheet: TabularSource) -> SheetEvidenceProfile:
    """Pass 1: Build an immutable, domain-agnostic Zero-PII SheetEvidenceProfile."""
    seen_names: set[str] = set()
    clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]
    total_rows = len(sheet.rows)

    col_profiles: list[ColumnEvidenceProfile] = []
    candidate_keys: list[str] = []
    str_columns: dict[str, list[str | None]] = {}

    for col_idx, (raw_header, col_name) in enumerate(zip(sheet.headers, clean_names)):
        raw_vals = [
            _normalize_raw_token(row[col_idx] if col_idx < len(row) else None)
            for row in sheet.rows
        ]
        str_columns[col_name] = [str(v) if v is not None else None for v in raw_vals]

        non_null = [v for v in raw_vals if v is not None]
        non_null_count = len(non_null)
        null_count = total_rows - non_null_count
        null_pct = round(null_count / total_rows, 4) if total_rows else 1.0

        distinct_strs = list(dict.fromkeys(str(v) for v in non_null))
        distinct_count = len(distinct_strs)
        cardinality_ratio = round(distinct_count / total_rows, 4) if total_rows else 0.0
        is_json_blob = any(
            isinstance(v, str) and (
                (v.strip().startswith("[") and v.strip().endswith("]"))
                or (v.strip().startswith("{") and v.strip().endswith("}"))
            )
            for v in non_null[:10]
        )
        is_candidate_key = (
            total_rows > 0 and null_count == 0 and distinct_count == total_rows and not is_json_blob
        )
        if is_candidate_key:
            candidate_keys.append(col_name)

        phys_counts = Counter(type(v).__name__ for v in non_null)

        # Scan ALL non-null rows for PII (not just first 50)
        pii_cat = detect_pii_category(col_name, non_null)
        is_pii = pii_cat != PIICategory.NONE

        pattern_hits: list[ValuePatternHit] = []
        pattern_ratio_map: dict[str, float] = {}
        discovered_units: list[str] = []
        validated_iso: list[str] = []
        cell_pii_redactions = 0

        if non_null_count > 0:
            non_null_strs = [
                str(v).strip() if isinstance(v, (str, int, float)) else ""
                for v in non_null
            ]
            for pname, pregex in _VALUE_REGEXES:
                matched = [s for s in non_null_strs if s and pregex.match(s)]
                if matched:
                    ratio = round(len(matched) / non_null_count, 4)
                    pattern_ratio_map[pname] = ratio

                    if pname == "number_with_trailing_unit":
                        discovered_units = sorted(
                            {
                                m.group(1)
                                for s in matched
                                if (m := pregex.match(s)) is not None
                            }
                        )[:15]

                    if pname == "three_letter_token_candidate":
                        validated_iso = sorted(
                            {s.upper() for s in matched if s.upper() in _ISO_4217_REF}
                        )

                    if is_pii:
                        examples = [f"[REDACTED:{pii_cat.value.upper()}]"]
                    else:
                        examples = []
                        for s in matched[:5]:
                            scrubbed = _scrub_inline_pii(s)[0][:64]
                            if scrubbed not in examples:
                                examples.append(scrubbed)
                            if len(examples) >= 3:
                                break

                    pattern_hits.append(
                        ValuePatternHit(
                            pattern_name=pname,
                            match_count=len(matched),
                            match_ratio=ratio,
                            examples_redacted=examples,
                        )
                    )

            temporal_native = sum(1 for v in non_null if isinstance(v, (date, datetime)))
            if temporal_native:
                ratio = round(temporal_native / non_null_count, 4)
                pattern_ratio_map["native_temporal"] = ratio
                pattern_hits.append(
                    ValuePatternHit(
                        pattern_name="native_temporal",
                        match_count=temporal_native,
                        match_ratio=ratio,
                        examples_redacted=[],
                    )
                )

        num_dist = None if is_pii else _compute_numeric_distribution(non_null)

        # Strict Zero-PII top values (scrub inline PII even in free-text columns!)
        if is_pii:
            top_values: list[tuple[str, int]] = [(f"[REDACTED:{pii_cat.value.upper()}]", non_null_count)]
        else:
            scrubbed_vals: list[str] = []
            for v in non_null:
                scrubbed, r_cnt = _scrub_inline_pii(str(v))
                cell_pii_redactions += r_cnt
                scrubbed_vals.append(scrubbed[:80])
            top_values = Counter(scrubbed_vals).most_common(10)

        contradictions = _detect_contradictions(non_null, pattern_ratio_map, distinct_strs, num_dist)
        if cell_pii_redactions > 0:
            contradictions.append(
                ContradictionFlag(
                    code="inline_pii_in_free_text",
                    description=f"Detected and masked {cell_pii_redactions} PII token(s) inside text values.",
                    severity=ContradictionSeverity.HIGH,
                )
            )

        col_profiles.append(
            ColumnEvidenceProfile(
                column_name=col_name,
                raw_header=raw_header,
                total_rows=total_rows,
                non_null_count=non_null_count,
                null_count=null_count,
                null_pct=null_pct,
                distinct_count=distinct_count,
                cardinality_ratio=cardinality_ratio,
                is_candidate_key=is_candidate_key,
                is_constant=distinct_count <= 1,
                physical_types_observed=dict(phys_counts),
                pattern_evidence=sorted(pattern_hits, key=lambda h: h.match_ratio, reverse=True),
                discovered_unit_tokens=discovered_units,
                validated_iso_currencies=validated_iso,
                top_values_redacted=top_values,
                numeric_distribution=num_dist,
                pii_category=pii_cat,
                is_pii=is_pii,
                cell_level_pii_redactions=cell_pii_redactions,
                contradictions=contradictions,
            )
        )

    df_raw = pl.DataFrame(str_columns, strict=False)
    exact_dupes = df_raw.height - df_raw.unique(maintain_order=True).height

    # Composite candidate keys (2-column combinations when neither column alone is unique)
    composite_keys: list[CompositeCandidateKey] = []
    non_key_cols = [c.column_name for c in col_profiles if not c.is_candidate_key and not c.is_constant and c.null_count == 0]
    composite_eval_cols = non_key_cols[:8]
    if total_rows >= 2 and len(composite_eval_cols) >= 2:
        for col_a, col_b in combinations(composite_eval_cols, 2):
            uniq_cnt = df_raw.select([col_a, col_b]).unique().height
            if uniq_cnt == total_rows:
                composite_keys.append(
                    CompositeCandidateKey(
                        columns=[col_a, col_b],
                        distinct_tuples=uniq_cnt,
                        total_rows=total_rows,
                    )
                )

    # Measured single & composite functional dependencies (actual support, coverage, confidence, exceptions)
    func_deps: list[MeasuredFunctionalDependency] = []
    single_det_count = 0
    composite_det_eval_count = 0
    if df_raw.height >= 4:
        det_candidates: list[list[str]] = [
            [c.column_name]
            for c in col_profiles
            if not c.is_candidate_key and not c.is_constant and 2 <= c.distinct_count <= max(2, int(df_raw.height * 0.8))
        ]
        single_det_count = len(det_candidates)
        # Also include 2-column composite determinants (up to 6 pairs from top 4 eligible columns)
        low_cols = [c[0] for c in det_candidates[:4]]
        composite_det_eval_count = len(low_cols)
        for ca, cb in combinations(low_cols, 2):
            det_candidates.append([ca, cb])

        for det_cols in det_candidates:
            sub = df_raw.filter(pl.all_horizontal([pl.col(c).is_not_null() for c in det_cols]))
            if sub.height < 4:
                continue
            coverage = round(sub.height / df_raw.height, 4)
            for tgt in col_profiles:
                if tgt.column_name in det_cols or tgt.is_constant:
                    continue
                grp = sub.group_by(det_cols).agg(pl.col(tgt.column_name).n_unique().alias("u"))
                if grp.height == 0:
                    continue
                clean_groups = grp.filter(pl.col("u") <= 1).height
                exceptions = grp.height - clean_groups
                conf = round(clean_groups / grp.height, 4)
                if conf >= 0.90:
                    func_deps.append(
                        MeasuredFunctionalDependency(
                            determinant_columns=det_cols,
                            dependent_columns=[tgt.column_name],
                            support=sub.height,
                            coverage=coverage,
                            confidence=conf,
                            exception_count=exceptions,
                        )
                    )

    search_coverage = SearchCoverageMetadata(
        composite_key_search_bounded=len(non_key_cols) > 8,
        composite_key_columns_evaluated=len(composite_eval_cols),
        composite_key_eligible_columns=len(non_key_cols),
        fd_search_bounded=single_det_count > 4,
        fd_composite_columns_evaluated=composite_det_eval_count,
        fd_eligible_columns=single_det_count,
    )

    return SheetEvidenceProfile(
        sheet_id=sheet.sheet_id,
        source_file=sheet.source_file,
        sheet_name=sheet.sheet_name,
        row_count=total_rows,
        column_count=len(clean_names),
        header_row_index=sheet.header_row_index,
        footer_rows_stripped=sheet.footer_rows_stripped,
        exact_duplicate_rows=exact_dupes,
        columns=col_profiles,
        candidate_keys=candidate_keys,
        composite_candidate_keys=composite_keys,
        functional_dependencies=func_deps,
        search_coverage=search_coverage,
    )


def build_batch_evidence_profile(sheets: Sequence[TabularSource]) -> BatchEvidenceProfile:
    """Profile all sheets and classify cross-sheet overlaps (fk_candidate vs shared_category)."""
    sheet_profiles = [profile_sheet_evidence(s) for s in sheets]
    overlaps: list[CrossSheetOverlapEvidence] = []

    col_meta: dict[tuple[str, str], ColumnEvidenceProfile] = {
        (prof.sheet_id, col_prof.column_name): col_prof
        for prof in sheet_profiles
        for col_prof in prof.columns
    }

    value_sets: dict[tuple[str, str], set[str]] = {}
    for sheet, prof in zip(sheets, sheet_profiles):
        for col_idx, col_prof in enumerate(prof.columns):
            if col_prof.is_pii or col_prof.is_constant:
                continue
            vals = {
                str(v).strip().lower()
                for row in sheet.rows
                if col_idx < len(row) and (v := _normalize_raw_token(row[col_idx])) is not None
            }
            if vals:
                value_sets[(prof.sheet_id, col_prof.column_name)] = vals

    keys = list(value_sets.keys())
    for i in range(len(keys)):
        s_a, c_a = keys[i]
        vals_a = value_sets[(s_a, c_a)]
        for j in range(i + 1, len(keys)):
            s_b, c_b = keys[j]
            if s_a == s_b:
                continue
            vals_b = value_sets[(s_b, c_b)]
            inter = len(vals_a & vals_b)
            if inter == 0:
                continue

            meta_a = col_meta[(s_a, c_a)]
            meta_b = col_meta[(s_b, c_b)]

            for src_s, src_c, src_vals, src_meta, tgt_s, tgt_c, tgt_vals, tgt_meta in (
                (s_a, c_a, vals_a, meta_a, s_b, c_b, vals_b, meta_b),
                (s_b, c_b, vals_b, meta_b, s_a, c_a, vals_a, meta_a),
            ):
                ratio = round(inter / len(src_vals), 4)
                if ratio < 0.5:
                    continue
                reverse_ratio = round(inter / len(tgt_vals), 4)
                src_types = set(src_meta.physical_types_observed.keys())
                tgt_types = set(tgt_meta.physical_types_observed.keys())
                num_types = {"int", "float"}
                phys_compat = bool(src_types & tgt_types) or (bool(src_types & num_types) and bool(tgt_types & num_types))

                signals: list[str] = []
                if tgt_meta.is_candidate_key:
                    signals.append("target_is_candidate_key")
                if tgt_meta.null_pct == 0.0:
                    signals.append("zero_nulls_in_target")
                if phys_compat:
                    signals.append("physical_types_compatible")
                if not src_meta.is_candidate_key and tgt_meta.is_candidate_key:
                    signals.append("many_to_one_cardinality")
                if src_meta.cardinality_ratio < 0.25 and tgt_meta.cardinality_ratio < 0.25:
                    signals.append("low_cardinality_domain_overlap")
                if ratio >= 0.8 and reverse_ratio >= 0.8:
                    signals.append("high_bidirectional_overlap")

                confidence = ratio * 0.45
                if tgt_meta.is_candidate_key:
                    confidence += 0.30
                if phys_compat:
                    confidence += 0.15
                if tgt_meta.null_pct == 0.0:
                    confidence += 0.10
                confidence = round(min(1.0, confidence), 4)

                if tgt_meta.is_candidate_key and len(src_vals) >= 2 and phys_compat:
                    kind = "fk_candidate"
                elif (
                    not src_meta.is_candidate_key
                    and not tgt_meta.is_candidate_key
                    and phys_compat
                    and (src_meta.cardinality_ratio < 0.5 or (ratio >= 0.8 and reverse_ratio >= 0.8))
                ):
                    kind = "shared_category"
                elif not phys_compat or ratio < 0.7:
                    kind = "coincidental"
                else:
                    kind = "ambiguous_overlap"

                overlaps.append(
                    CrossSheetOverlapEvidence(
                        source_sheet=src_s,
                        source_column=src_c,
                        target_sheet=tgt_s,
                        target_column=tgt_c,
                        overlap_ratio=ratio,
                        reverse_overlap_ratio=reverse_ratio,
                        distinct_source=src_meta.distinct_count,
                        distinct_target=tgt_meta.distinct_count,
                        null_ratio_source=src_meta.null_pct,
                        null_ratio_target=tgt_meta.null_pct,
                        cardinality_ratio_source=src_meta.cardinality_ratio,
                        cardinality_ratio_target=tgt_meta.cardinality_ratio,
                        physical_type_compatible=phys_compat,
                        source_is_unique=src_meta.is_candidate_key,
                        target_is_unique=tgt_meta.is_candidate_key,
                        evidence_confidence=confidence,
                        relationship_signals=signals,
                        likely_relationship_kind=kind,
                    )
                )

    return BatchEvidenceProfile(sheets=sheet_profiles, cross_sheet_overlaps=overlaps)
