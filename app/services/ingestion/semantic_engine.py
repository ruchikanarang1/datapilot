from __future__ import annotations

import json
import re
from typing import Any, Literal

import structlog
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.schemas.cleaning_plan import (
    BatchEvidenceProfile,
    ColumnEvidenceProfile,
    ContradictionSeverity,
    SheetEvidenceProfile,
)
from app.schemas.semantic_understanding import (
    BatchSemanticUnderstanding,
    BusinessRole,
    ColumnSemanticUnderstanding,
    CrossTableSemanticLink,
    GrainHypothesis,
    SemanticInterpretationMeta,
    SemanticProvenanceRecord,
    TableKind,
    TableSemanticUnderstanding,
)
from app.services.llm import llm

logger = structlog.get_logger(__name__)

# Name-hint patterns ONLY used to detect contradictions against measured value evidence
_NAME_HINT_NUMERIC = re.compile(r"(price|cost|amount|amt|qty|quantity|total|rate|revenue|sales|margin|weight|dosage)", re.I)
_NAME_HINT_TEMPORAL = re.compile(r"(date|dt|time|timestamp|created_at|updated_at|dob|month|period)", re.I)
_NAME_HINT_ID = re.compile(r"(^id$|_id$|_no$|_num$|_code$|_key$|_sku$|ref$)", re.I)


class _LLMColumnProposal(BaseModel):
    column_name: str
    semantic_name: str
    description: str
    business_role: BusinessRole
    semantic_type: str
    unit: str | None = None
    currency: str | None = None
    alternative_interpretations: list[str] = Field(default_factory=list)
    llm_confidence: float = Field(..., ge=0.0, le=1.0)


class _LLMTableProposal(BaseModel):
    sheet_id: str
    business_purpose: str
    business_domain: str
    row_representation: str
    table_kind: TableKind
    contains_snapshots_or_history: bool = False
    grain_description: str
    llm_confidence: float = Field(..., ge=0.0, le=1.0)
    columns: list[_LLMColumnProposal] = Field(default_factory=list)


class _LLMBatchProposal(BaseModel):
    tables: list[_LLMTableProposal] = Field(default_factory=list)


_semantic_llm = llm.with_structured_output(_LLMBatchProposal)


def _humanize_name(col_name: str) -> str:
    return " ".join(part.capitalize() for part in col_name.replace("-", "_").split("_") if part) or col_name


def _infer_column_from_evidence(
    sheet: SheetEvidenceProfile,
    col: ColumnEvidenceProfile,
    fk_cols: set[str],
    composite_key_cols: set[str],
) -> tuple[BusinessRole, str, str, str | None, str | None, list[str], list[str], float, list[str]]:
    """Infer column role, types, unit/currency, evidence, contradictions, base_score, alternatives."""
    ratios = {h.pattern_name: h.match_ratio for h in col.pattern_evidence}
    supporting: list[str] = []
    contradicting: list[str] = [f"{c.code}: {c.description}" for c in col.contradictions]
    alternatives: list[str] = []

    if col.is_pii:
        supporting.append(f"pii_category={col.pii_category.value}")
        return (
            BusinessRole.PII,
            "TEXT",
            f"pii_{col.pii_category.value}",
            None,
            None,
            supporting,
            contradicting,
            0.94,
            alternatives,
        )

    if sheet.row_count < 2 or col.is_constant or col.null_pct >= 0.8:
        contradicting.append(
            f"insufficient_evidence: rows={sheet.row_count}, distinct={col.distinct_count}, null_pct={col.null_pct}"
        )
        return (
            BusinessRole.UNKNOWN,
            "TEXT",
            "unresolved",
            None,
            None,
            supporting,
            contradicting,
            0.30,
            ["constant_attribute", "placeholder_column"],
        )

    unit: str | None = col.discovered_unit_tokens[0] if col.discovered_unit_tokens else None
    currency: str | None = col.validated_iso_currencies[0] if len(col.validated_iso_currencies) == 1 else None
    if len(col.validated_iso_currencies) > 1:
        supporting.append(f"multiple_iso_currencies={col.validated_iso_currencies[:4]}")

    # 1. Measurement with embedded unit
    if col.discovered_unit_tokens and ratios.get("number_with_trailing_unit", 0.0) >= 0.3:
        supporting.append(f"number_with_trailing_unit={ratios['number_with_trailing_unit']}")
        supporting.append(f"unit_tokens={col.discovered_unit_tokens[:4]}")
        return (
            BusinessRole.MEASURE,
            "NUMERIC",
            "measurement_with_unit",
            unit,
            None,
            supporting,
            contradicting,
            0.86,
            ["attribute_text"],
        )

    # 2. Temporal
    temp_ratio = max(
        ratios.get("native_temporal", 0.0),
        ratios.get("temporal_iso", 0.0),
        ratios.get("temporal_slash_date", 0.0),
        ratios.get("temporal_text_month_date", 0.0),
        ratios.get("temporal_monthly_period", 0.0),
    )
    if temp_ratio >= 0.5:
        supporting.append(f"temporal_pattern_ratio={temp_ratio}")
        return (
            BusinessRole.TIMESTAMP,
            "DATE" if ratios.get("temporal_monthly_period", 0.0) < 0.5 else "PERIOD",
            "calendar_date_or_period",
            None,
            None,
            supporting,
            contradicting,
            0.86 if not col.contradictions else 0.74,
            ["string_label"],
        )

    # 3. Currency code column
    if col.validated_iso_currencies and ratios.get("three_letter_token_candidate", 0.0) >= 0.4:
        supporting.append(f"validated_iso_currencies={col.validated_iso_currencies[:5]}")
        return (
            BusinessRole.CATEGORY,
            "TEXT",
            "currency_code",
            None,
            currency,
            supporting,
            contradicting,
            0.85 if not col.contradictions else 0.65,
            ["generic_3letter_code"],
        )

    # 4. Boolean / Status
    if ratios.get("boolean_token", 0.0) >= 0.6:
        supporting.append(f"boolean_token={ratios['boolean_token']}")
        return (
            BusinessRole.STATUS,
            "BOOLEAN",
            "boolean_flag",
            None,
            None,
            supporting,
            contradicting,
            0.88,
            ["categorical_code"],
        )

    # 5. Ratio / Percentage
    pct_ratio = max(ratios.get("percent_suffix", 0.0), ratios.get("percentage_token", 0.0))
    if pct_ratio >= 0.25:
        supporting.append(f"percent_suffix={pct_ratio}")
        return (
            BusinessRole.DERIVED_METRIC,
            "NUMERIC",
            "ratio_or_percentage",
            "%",
            None,
            supporting,
            contradicting,
            0.83,
            ["integer_measure"],
        )

    # 5b. Monetary amounts (check BEFORE candidate-key so unique dollar amounts aren't mistaken for IDs)
    if ratios.get("currency_symbol_amount", 0.0) >= 0.3 or ratios.get("accounting_negative", 0.0) >= 0.1:
        supporting.append("currency_or_accounting_amount_pattern")
        return (
            BusinessRole.MEASURE,
            "NUMERIC",
            "monetary_amount",
            None,
            currency,
            supporting,
            contradicting,
            0.86,
            ["numeric_attribute"],
        )

    # 6. Foreign key vs Primary/Composite identifier
    is_id_pattern = (
        ratios.get("alphanumeric_code", 0.0) >= 0.5
        or ratios.get("identifier_prefix_digits", 0.0) >= 0.5
    )
    if col.column_name in fk_cols:
        supporting.append("cross_sheet_fk_candidate")
        if is_id_pattern:
            supporting.append("structured_identifier_pattern")
        return (
            BusinessRole.FOREIGN_KEY,
            "TEXT",
            "foreign_key_identifier",
            None,
            None,
            supporting,
            contradicting,
            0.88 if is_id_pattern else 0.78,
            ["primary_identifier"],
        )

    is_integer_candidate_key = (
        col.is_candidate_key
        and col.numeric_distribution is not None
        and col.numeric_distribution.min_value >= 100
        and col.numeric_distribution.locale_dot_decimal_count == 0
        and col.numeric_distribution.locale_comma_decimal_count == 0
        and col.numeric_distribution.iqr_outlier_count == 0
        and (col.numeric_distribution.max_value - col.numeric_distribution.min_value) == (col.distinct_count - 1)
        and not col.discovered_unit_tokens
        and not col.validated_iso_currencies
        and ratios.get("currency_symbol_amount", 0.0) == 0.0
    )
    if (col.is_candidate_key and col.numeric_distribution is None) or is_integer_candidate_key:
        supporting.append("unique_non_null_candidate_key")
        if is_integer_candidate_key:
            supporting.append("non_negative_integer_sequence_without_units")
        return (
            BusinessRole.IDENTIFIER,
            "INTEGER" if is_integer_candidate_key else "TEXT",
            "numeric_entity_identifier" if is_integer_candidate_key else "entity_identifier",
            None,
            None,
            supporting,
            contradicting,
            0.76 if is_integer_candidate_key else (0.90 if is_id_pattern else 0.80),
            ["numeric_measure"] if is_integer_candidate_key else ["unique_attribute"],
        )

    is_small_int_key = (
        col.column_name in composite_key_cols
        and col.numeric_distribution is not None
        and col.numeric_distribution.min_value >= 0
        and col.numeric_distribution.max_value <= 100
        and not col.discovered_unit_tokens
        and not col.validated_iso_currencies
    )
    if col.column_name in composite_key_cols and (is_id_pattern or col.numeric_distribution is None or is_small_int_key):
        supporting.append("composite_key_participant")
        return (
            BusinessRole.IDENTIFIER,
            "TEXT" if col.numeric_distribution is None else "INTEGER",
            "composite_key_identifier",
            None,
            None,
            supporting,
            contradicting,
            0.84,
            ["dimension_attribute"],
        )

    if is_id_pattern:
        supporting.append(
            f"alphanumeric_code={ratios.get('alphanumeric_code', 0.0)}, "
            f"prefix_digits={ratios.get('identifier_prefix_digits', 0.0)}"
        )
        if not col.is_candidate_key and col.cardinality_ratio <= 0.15 and sheet.row_count >= 10:
            supporting.append(f"low_cardinality_code (ratio={col.cardinality_ratio})")
            return (
                BusinessRole.CATEGORY,
                "TEXT",
                "categorical_code",
                None,
                None,
                supporting,
                contradicting,
                0.72,
                ["repeating_identifier"],
            )
        return (
            BusinessRole.IDENTIFIER,
            "TEXT",
            "repeating_or_reference_identifier",
            None,
            None,
            supporting,
            contradicting,
            0.78,
            ["categorical_code"],
        )

    # 7. Monetary / Numeric Measure
    if ratios.get("currency_symbol_amount", 0.0) >= 0.3 or ratios.get("accounting_negative", 0.0) >= 0.1:
        supporting.append("currency_or_accounting_amount_pattern")
        return (
            BusinessRole.MEASURE,
            "NUMERIC",
            "monetary_amount",
            None,
            currency,
            supporting,
            contradicting,
            0.86,
            ["numeric_attribute"],
        )

    if col.numeric_distribution is not None and ratios.get("numeric_plain", 0.0) >= 0.5:
        supporting.append(
            f"numeric_plain={ratios['numeric_plain']}, range=[{col.numeric_distribution.min_value}, {col.numeric_distribution.max_value}]"
        )
        return (
            BusinessRole.MEASURE,
            "NUMERIC",
            "quantitative_measure",
            unit,
            None,
            supporting,
            contradicting,
            0.82,
            ["numeric_identifier_or_dimension"],
        )

    # 8. Categorical / Status / Dimension vs Unknown
    if col.distinct_count >= 2 and col.distinct_count < sheet.row_count and (col.cardinality_ratio <= 0.55 or sheet.row_count <= 8):
        supporting.append(f"low_cardinality_ratio={col.cardinality_ratio} ({col.distinct_count} distinct)")
        return (
            BusinessRole.CATEGORY,
            "TEXT",
            "categorical_dimension",
            None,
            None,
            supporting,
            contradicting,
            0.74,
            ["free_text"],
        )

    if col.is_constant or col.null_pct >= 0.8 or sheet.row_count < 2:
        contradicting.append(
            f"insufficient_evidence: rows={sheet.row_count}, distinct={col.distinct_count}, null_pct={col.null_pct}"
        )
        return (
            BusinessRole.UNKNOWN,
            "TEXT",
            "unresolved",
            None,
            None,
            supporting,
            contradicting,
            0.30,
            ["constant_attribute", "placeholder_column"],
        )

    supporting.append(f"high_cardinality_text (distinct={col.distinct_count})")
    return (
        BusinessRole.ATTRIBUTE,
        "TEXT",
        "descriptive_text",
        None,
        None,
        supporting,
        contradicting,
        0.60,
        ["free_text_notes", "unresolved_identifier"],
    )


def _check_name_value_contradiction(
    col: ColumnEvidenceProfile,
    inferred_role: BusinessRole,
) -> str | None:
    """Detect misleading column names that contradict measured value evidence."""
    name = col.column_name
    if _NAME_HINT_NUMERIC.search(name) and inferred_role in (
        BusinessRole.TIMESTAMP,
        BusinessRole.CATEGORY,
        BusinessRole.STATUS,
        BusinessRole.IDENTIFIER,
    ):
        return f"column_name '{name}' suggests numeric measure, but value evidence indicates '{inferred_role.value}'."
    if _NAME_HINT_TEMPORAL.search(name) and inferred_role in (
        BusinessRole.MEASURE,
        BusinessRole.IDENTIFIER,
        BusinessRole.STATUS,
    ):
        return f"column_name '{name}' suggests temporal date, but value evidence indicates '{inferred_role.value}'."
    if _NAME_HINT_ID.search(name) and inferred_role in (BusinessRole.MEASURE, BusinessRole.TIMESTAMP):
        return f"column_name '{name}' suggests identifier, but value evidence indicates '{inferred_role.value}'."
    return None


def _calibrate_confidence(
    base_score: float,
    col: ColumnEvidenceProfile,
    contradictions: list[str],
    *,
    llm_confidence: float | None = None,
    llm_agrees: bool = True,
) -> float:
    """Deterministic confidence calibration from evidence quality, agreement, and ambiguity."""
    score = base_score
    if col.null_pct == 0.0 and col.total_rows >= 3:
        score += 0.04
    elif col.null_pct > 0.70:
        score -= 0.18

    for c in col.contradictions:
        if c.severity == ContradictionSeverity.HIGH:
            score -= 0.15
        elif c.severity == ContradictionSeverity.WARNING:
            score -= 0.08

    if any("column_name" in item for item in contradictions):
        score -= 0.18

    if not llm_agrees:
        score -= 0.22
    elif llm_confidence is not None:
        score = 0.7 * score + 0.3 * llm_confidence

    return round(max(0.05, min(0.98, score)), 4)


def _infer_table_grain_and_kind(
    sheet: SheetEvidenceProfile,
    col_understandings: list[ColumnSemanticUnderstanding],
) -> tuple[GrainHypothesis, list[GrainHypothesis], TableKind, bool, list[str], list[str], float]:
    """Treat table grain as a first-class concept using candidate keys, composite keys, and FDs."""
    supporting: list[str] = []
    contradicting: list[str] = []
    alternatives: list[GrainHypothesis] = []
    cu_map = {c.column_name: c for c in col_understandings}

    if sheet.row_count < 2:
        contradicting.append(f"insufficient_rows (row_count={sheet.row_count})")
        return (
            GrainHypothesis(
                grain_description="unresolved",
                key_columns=[],
                is_composite=False,
                supporting_evidence=[],
                contradicting_evidence=contradicting,
                confidence=0.25,
            ),
            alternatives,
            TableKind.UNKNOWN,
            False,
            supporting,
            contradicting,
            0.25,
        )

    # Filter candidate keys: prefer IDENTIFIER keys; exclude PII, measures, timestamps, categories
    non_measure_cks = [
        ck
        for ck in sheet.candidate_keys
        if cu_map.get(ck) is not None
        and cu_map[ck].business_role == BusinessRole.IDENTIFIER
    ]
    if not non_measure_cks:
        non_measure_cks = [
            ck
            for ck in sheet.candidate_keys
            if cu_map.get(ck) is not None
            and cu_map[ck].business_role not in (
                BusinessRole.PII,
                BusinessRole.MEASURE,
                BusinessRole.DERIVED_METRIC,
                BusinessRole.TIMESTAMP,
                BusinessRole.CATEGORY,
                BusinessRole.STATUS,
            )
        ]

    if non_measure_cks:
        pk = non_measure_cks[0]
        supporting.append(f"unique_non_null_candidate_key={pk}")
        if len(non_measure_cks) > 1:
            contradicting.append(f"multiple_competing_candidate_keys={non_measure_cks}")
            for alt_ck in non_measure_cks[1:]:
                alternatives.append(
                    GrainHypothesis(
                        grain_description=f"one row per {alt_ck}",
                        key_columns=[alt_ck],
                        is_composite=False,
                        supporting_evidence=[f"unique_non_null_candidate_key={alt_ck}"],
                        confidence=0.72,
                    )
                )
        primary_grain = GrainHypothesis(
            grain_description=f"one row per {pk}",
            key_columns=[pk],
            is_composite=False,
            supporting_evidence=list(supporting),
            contradicting_evidence=list(contradicting),
            confidence=0.90 if len(non_measure_cks) == 1 else 0.72,
        )
    elif sheet.composite_candidate_keys:
        comp = sheet.composite_candidate_keys[0]
        supporting.append(f"composite_candidate_key={comp.columns} ({comp.distinct_tuples}/{comp.total_rows} unique)")
        # Note any repeating non-unique identifiers (e.g. order_id in order_lines or payments)
        repeating_ids = [
            c.column_name
            for c in col_understandings
            if c.business_role in (BusinessRole.IDENTIFIER, BusinessRole.FOREIGN_KEY)
            and c.column_name not in sheet.candidate_keys
        ]
        if repeating_ids:
            supporting.append(f"repeating_parent_identifiers={repeating_ids}")
        primary_grain = GrainHypothesis(
            grain_description=f"one row per ({', '.join(comp.columns)})",
            key_columns=comp.columns,
            is_composite=True,
            supporting_evidence=list(supporting),
            contradicting_evidence=list(contradicting),
            confidence=0.87,
        )
    else:
        # Check if all columns are low-confidence / unresolved
        avg_conf = sum(c.inference.calibrated_confidence for c in col_understandings) / max(1, len(col_understandings))
        contradicting.append("no_single_or_composite_candidate_key_found")
        if avg_conf < 0.65:
            return (
                GrainHypothesis(
                    grain_description="unresolved",
                    key_columns=[],
                    is_composite=False,
                    supporting_evidence=[],
                    contradicting_evidence=contradicting,
                    confidence=round(avg_conf, 4),
                ),
                alternatives,
                TableKind.UNKNOWN,
                False,
                supporting,
                contradicting,
                round(avg_conf, 4),
            )
        primary_grain = GrainHypothesis(
            grain_description="event or record-level grain (no unique natural key)",
            key_columns=[],
            is_composite=False,
            supporting_evidence=[f"row_count={sheet.row_count}"],
            contradicting_evidence=contradicting,
            confidence=0.60,
        )

    # Infer TableKind from roles + grain structure
    roles = {c.business_role for c in col_understandings}
    ts_cols = [c for c in col_understandings if c.business_role == BusinessRole.TIMESTAMP]
    has_ts = bool(ts_cols)
    has_measure = BusinessRole.MEASURE in roles or BusinessRole.DERIVED_METRIC in roles
    has_fk = BusinessRole.FOREIGN_KEY in roles
    has_status = BusinessRole.STATUS in roles
    ts_in_composite_key = primary_grain.is_composite and any(
        cu_map.get(k) is not None and cu_map[k].business_role == BusinessRole.TIMESTAMP
        for k in primary_grain.key_columns
    )

    if ts_in_composite_key and has_measure:
        table_kind = TableKind.SNAPSHOT
    elif (len(ts_cols) >= 2 and not has_measure) or (ts_in_composite_key and has_status and not has_measure):
        table_kind = TableKind.HISTORICAL
    elif has_ts and has_measure:
        table_kind = TableKind.TRANSACTIONAL
    elif has_ts and not has_measure:
        table_kind = TableKind.EVENT_BASED
    elif non_measure_cks and not has_ts and not has_fk:
        table_kind = TableKind.MASTER_REFERENCE
    elif has_measure and not primary_grain.key_columns:
        table_kind = TableKind.AGGREGATE
    else:
        table_kind = TableKind.TRANSACTIONAL if has_fk else TableKind.MASTER_REFERENCE

    has_history = has_ts and (table_kind in (TableKind.SNAPSHOT, TableKind.HISTORICAL, TableKind.TRANSACTIONAL, TableKind.EVENT_BASED))
    return (
        primary_grain,
        alternatives,
        table_kind,
        has_history,
        supporting,
        contradicting,
        primary_grain.confidence,
    )


def _build_cross_table_links(
    evidence: BatchEvidenceProfile,
    table_map: dict[str, TableSemanticUnderstanding],
) -> list[CrossTableSemanticLink]:
    """Use overlap and column semantic evidence to identify FKs, shared entities, and conflicts."""
    links: list[CrossTableSemanticLink] = []
    seen_pairs: set[tuple[str, str, str, str]] = set()

    for ov in evidence.cross_sheet_overlaps:
        pair = (ov.source_sheet, ov.source_column, ov.target_sheet, ov.target_column)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        src_t = table_map.get(ov.source_sheet)
        tgt_t = table_map.get(ov.target_sheet)
        src_c = next((c for c in src_t.columns if c.column_name == ov.source_column), None) if src_t else None
        tgt_c = next((c for c in tgt_t.columns if c.column_name == ov.target_column), None) if tgt_t else None

        if not ov.physical_type_compatible or (src_c and tgt_c and src_c.business_role != tgt_c.business_role and {src_c.business_role, tgt_c.business_role} & {BusinessRole.MEASURE, BusinessRole.TIMESTAMP}):
            links.append(
                CrossTableSemanticLink(
                    source_sheet=ov.source_sheet,
                    source_column=ov.source_column,
                    target_sheet=ov.target_sheet,
                    target_column=ov.target_column,
                    link_kind="conflicting_interpretation",
                    description=(
                        f"Overlapping values but incompatible types/roles between "
                        f"{ov.source_sheet}.{ov.source_column} and {ov.target_sheet}.{ov.target_column}."
                    ),
                    supporting_evidence=[f"overlap_ratio={ov.overlap_ratio}"],
                    contradicting_evidence=[f"physical_type_compatible={ov.physical_type_compatible}"],
                    confidence=0.75,
                )
            )
            continue

        if ov.likely_relationship_kind == "fk_candidate" and ov.evidence_confidence >= 0.65:
            link_kind: Literal["foreign_key_reference", "master_detail"] = (
                "master_detail"
                if (tgt_t and tgt_t.table_kind == TableKind.MASTER_REFERENCE)
                else "foreign_key_reference"
            )
            links.append(
                CrossTableSemanticLink(
                    source_sheet=ov.source_sheet,
                    source_column=ov.source_column,
                    target_sheet=ov.target_sheet,
                    target_column=ov.target_column,
                    link_kind=link_kind,
                    description=(
                        f"{ov.source_sheet}.{ov.source_column} references "
                        f"{ov.target_sheet}.{ov.target_column}."
                    ),
                    supporting_evidence=[f"overlap={ov.overlap_ratio}", *ov.relationship_signals],
                    confidence=ov.evidence_confidence,
                )
            )
        elif ov.likely_relationship_kind == "shared_category":
            links.append(
                CrossTableSemanticLink(
                    source_sheet=ov.source_sheet,
                    source_column=ov.source_column,
                    target_sheet=ov.target_sheet,
                    target_column=ov.target_column,
                    link_kind="shared_entity",
                    description=(
                        f"Shared categorical/entity domain between "
                        f"{ov.source_sheet}.{ov.source_column} and {ov.target_sheet}.{ov.target_column}."
                    ),
                    supporting_evidence=[f"overlap={ov.overlap_ratio}", *ov.relationship_signals],
                    confidence=ov.evidence_confidence,
                )
            )

    # Also check same-named columns across sheets with conflicting semantic roles or units
    sheet_ids = list(table_map.keys())
    for i in range(len(sheet_ids)):
        for j in range(i + 1, len(sheet_ids)):
            ta, tb = table_map[sheet_ids[i]], table_map[sheet_ids[j]]
            tb_cols = {c.column_name: c for c in tb.columns}
            for ca in ta.columns:
                cb = tb_cols.get(ca.column_name)
                if cb is None:
                    continue
                if ca.business_role != cb.business_role or ca.unit != cb.unit or ca.currency != cb.currency:
                    if ca.business_role == BusinessRole.UNKNOWN or cb.business_role == BusinessRole.UNKNOWN:
                        continue
                    links.append(
                        CrossTableSemanticLink(
                            source_sheet=ta.sheet_id,
                            source_column=ca.column_name,
                            target_sheet=tb.sheet_id,
                            target_column=cb.column_name,
                            link_kind="conflicting_interpretation",
                            description=(
                                f"Column '{ca.column_name}' has conflicting interpretations across "
                                f"'{ta.sheet_name}' ({ca.business_role.value}, unit={ca.unit}, curr={ca.currency}) and "
                                f"'{tb.sheet_name}' ({cb.business_role.value}, unit={cb.unit}, curr={cb.currency})."
                            ),
                            supporting_evidence=[f"shared_column_name={ca.column_name}"],
                            contradicting_evidence=[
                                f"{ta.sheet_id}:{ca.business_role.value}/{ca.unit}/{ca.currency}",
                                f"{tb.sheet_id}:{cb.business_role.value}/{cb.unit}/{cb.currency}",
                            ],
                            confidence=0.82,
                        )
                    )

    return links


async def build_batch_semantic_understanding(
    evidence: BatchEvidenceProfile,
    *,
    use_llm: bool = True,
) -> BatchSemanticUnderstanding:
    """Phase 2.1 Semantic Understanding Engine: Zero-PII LLM proposal + deterministic calibration."""
    llm_proposals: dict[str, _LLMTableProposal] = {}
    engine_mode: Literal["hybrid_llm_evidence", "deterministic_evidence"] = "deterministic_evidence"

    if use_llm:
        system_prompt = """
        You are a Principal Data Semanticist. You receive ONLY a Zero-PII BatchEvidenceProfile
        (pattern ratios, distributions, candidate keys, composite keys, FDs, cross-sheet overlaps).
        Never rely on column names alone — verify against value patterns and distributions.
        For each sheet, propose business_purpose, business_domain, row_representation, table_kind,
        grain_description, and per-column semantic_name, description, and business_role.
        """
        try:
            proposal: _LLMBatchProposal = await _semantic_llm.ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=json.dumps(evidence.model_dump(mode="json"))),
                ]
            )
            llm_proposals = {t.sheet_id: t for t in proposal.tables}
            engine_mode = "hybrid_llm_evidence"
        except Exception as exc:
            logger.warning("semantic_engine_llm_fallback", error=str(exc))

    fk_by_sheet: dict[str, set[str]] = {}
    for ov in evidence.cross_sheet_overlaps:
        if ov.likely_relationship_kind == "fk_candidate" and ov.evidence_confidence >= 0.65:
            fk_by_sheet.setdefault(ov.source_sheet, set()).add(ov.source_column)

    tables: list[TableSemanticUnderstanding] = []
    provenance: list[SemanticProvenanceRecord] = []

    for sheet in evidence.sheets:
        t_prop = llm_proposals.get(sheet.sheet_id)
        col_prop_map = {c.column_name: c for c in t_prop.columns} if t_prop else {}
        fk_cols = fk_by_sheet.get(sheet.sheet_id, set())
        comp_cols = set(sheet.composite_candidate_keys[0].columns) if sheet.composite_candidate_keys else set()

        col_understandings: list[ColumnSemanticUnderstanding] = []
        for col in sheet.columns:
            (
                ev_role,
                data_type,
                sem_type,
                unit,
                currency,
                supporting,
                contradicting,
                base_score,
                alternatives,
            ) = _infer_column_from_evidence(sheet, col, fk_cols, comp_cols)

            name_conflict = _check_name_value_contradiction(col, ev_role)
            if name_conflict:
                contradicting.append(name_conflict)

            c_prop = col_prop_map.get(col.column_name)
            llm_conf = c_prop.llm_confidence if c_prop else None
            llm_agrees = True
            if c_prop is not None and c_prop.business_role != ev_role and ev_role != BusinessRole.UNKNOWN:
                llm_agrees = False
                contradicting.append(
                    f"llm_proposed '{c_prop.business_role.value}' conflicts with value evidence '{ev_role.value}'."
                )
                alternatives.append(c_prop.business_role.value)

            calibrated = _calibrate_confidence(
                base_score,
                col,
                contradicting,
                llm_confidence=llm_conf,
                llm_agrees=llm_agrees,
            )
            unresolved = ev_role == BusinessRole.UNKNOWN or calibrated < 0.55
            is_ambiguous = bool(name_conflict or not llm_agrees or unresolved or any(c.severity != ContradictionSeverity.INFO for c in col.contradictions))
            safe_downstream = not unresolved and calibrated >= 0.60

            if col.is_candidate_key and ev_role == BusinessRole.IDENTIFIER:
                key_part: Literal["primary_candidate", "composite_key_part", "foreign_key_candidate", "none"] = "primary_candidate"
            elif col.column_name in comp_cols:
                key_part = "composite_key_part"
            elif col.column_name in fk_cols:
                key_part = "foreign_key_candidate"
            else:
                key_part = "none"

            sem_name = c_prop.semantic_name if (c_prop and llm_agrees) else _humanize_name(col.column_name)
            desc = (
                c_prop.description
                if (c_prop and llm_agrees)
                else f"Inferred {ev_role.value} ({sem_type}) from value/distribution evidence."
            )

            col_understandings.append(
                ColumnSemanticUnderstanding(
                    sheet_id=sheet.sheet_id,
                    column_name=col.column_name,
                    semantic_name=sem_name,
                    description=desc,
                    business_role=BusinessRole.UNKNOWN if unresolved and ev_role == BusinessRole.UNKNOWN else ev_role,
                    likely_data_type=data_type,
                    semantic_type=sem_type,
                    unit=unit or (c_prop.unit if c_prop else None),
                    currency=currency or (c_prop.currency if c_prop else None),
                    is_nullable=col.null_count > 0,
                    is_business_critical=ev_role in (BusinessRole.IDENTIFIER, BusinessRole.FOREIGN_KEY, BusinessRole.TIMESTAMP, BusinessRole.MEASURE),
                    key_participation=key_part,
                    is_ambiguous=is_ambiguous,
                    inference=SemanticInterpretationMeta(
                        proposed_interpretation=f"{ev_role.value}:{sem_type}",
                        supporting_evidence=supporting,
                        contradicting_evidence=contradicting,
                        raw_llm_confidence=llm_conf,
                        calibrated_confidence=calibrated,
                        alternative_interpretations=list(dict.fromkeys(alternatives)),
                        safe_for_downstream=safe_downstream,
                        unresolved=unresolved,
                        abstention_reason="Insufficient or contradicting evidence" if unresolved else None,
                    ),
                )
            )
            provenance.append(
                SemanticProvenanceRecord(
                    target=f"{sheet.sheet_id}.{col.column_name}",
                    decision_source="abstained" if unresolved else ("llm_calibrated" if c_prop else "evidence_calibrated"),
                    calibrated_confidence=calibrated,
                    unresolved=unresolved,
                    evidence_used=supporting,
                    contradictions_noted=contradicting,
                )
            )

        (
            primary_grain,
            alt_grains,
            table_kind,
            has_history,
            t_supp,
            t_contra,
            t_conf,
        ) = _infer_table_grain_and_kind(sheet, col_understandings)

        t_unresolved = primary_grain.grain_description == "unresolved" or t_conf < 0.50
        t_purpose = (
            t_prop.business_purpose
            if (t_prop and not t_unresolved)
            else f"{table_kind.value.replace('_', ' ').title()} dataset '{sheet.sheet_name}' ({primary_grain.grain_description})."
        )
        t_domain = t_prop.business_domain if t_prop else "general_operations"
        t_row_rep = t_prop.row_representation if (t_prop and not t_unresolved) else primary_grain.grain_description

        tables.append(
            TableSemanticUnderstanding(
                sheet_id=sheet.sheet_id,
                sheet_name=sheet.sheet_name,
                business_purpose=t_purpose,
                business_domain=t_domain,
                row_representation=t_row_rep,
                table_kind=table_kind,
                contains_snapshots_or_history=has_history,
                primary_grain=primary_grain,
                alternative_grains=alt_grains,
                columns=col_understandings,
                inference=SemanticInterpretationMeta(
                    proposed_interpretation=f"{table_kind.value} | {primary_grain.grain_description}",
                    supporting_evidence=t_supp,
                    contradicting_evidence=t_contra,
                    raw_llm_confidence=t_prop.llm_confidence if t_prop else None,
                    calibrated_confidence=t_conf,
                    safe_for_downstream=not t_unresolved,
                    unresolved=t_unresolved,
                    abstention_reason="Insufficient table grain evidence" if t_unresolved else None,
                ),
            )
        )
        provenance.append(
            SemanticProvenanceRecord(
                target=sheet.sheet_id,
                decision_source="abstained" if t_unresolved else ("llm_calibrated" if t_prop else "evidence_calibrated"),
                calibrated_confidence=t_conf,
                unresolved=t_unresolved,
                evidence_used=t_supp,
                contradictions_noted=t_contra,
            )
        )

    table_map = {t.sheet_id: t for t in tables}
    cross_links = _build_cross_table_links(evidence, table_map)

    return BatchSemanticUnderstanding(
        profile_version=evidence.profile_version,
        engine_mode=engine_mode,
        tables=tables,
        cross_table_links=cross_links,
        provenance=provenance,
    )
