from __future__ import annotations

import json
from collections import Counter
from typing import Any

import polars as pl
import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from app.schemas.cleaning_plan import (
    BatchEvidenceProfile,
    CleaningPlan,
    ColumnCleaningDecision,
    ColumnEvidenceProfile,
    CrossTableRule,
    CrossTableRuleType,
    InvestigationRequest,
    InvestigationRequestType,
    SemanticRole,
    SheetEvidenceProfile,
    TableCleaningDecision,
)
from app.schemas.relationship_graph import CanonicalRelationshipGraph, ValidationStatusGraph
from app.schemas.semantic_understanding import BatchSemanticUnderstanding
from app.services.ingestion.cleaner import sanitize_identifier
from app.services.ingestion.evidence_profiler import _scrub_inline_pii
from app.services.ingestion.excel_parser import ParsedSheet
from app.services.ingestion.operator_registry import default_operator_registry
from app.services.llm import llm

logger = structlog.get_logger(__name__)

_planner_llm = llm.with_structured_output(CleaningPlan)


def _fulfill_investigation_requests(
    requests: list[InvestigationRequest],
    sheets_by_id: dict[str, ParsedSheet],
    evidence: BatchEvidenceProfile,
) -> list[dict[str, Any]]:
    """Execute bounded, Zero-PII deterministic investigations requested by the AI Planner."""
    sheet_ev_map = {s.sheet_id: s for s in evidence.sheets}
    findings: list[dict[str, Any]] = []

    for req in requests[:6]:
        sheet = sheets_by_id.get(req.sheet_id)
        sev = sheet_ev_map.get(req.sheet_id)
        if sheet is None or sev is None:
            findings.append({"request": req.model_dump(), "error": "unknown_sheet"})
            continue

        seen_names: set[str] = set()
        clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]
        col_idx_map = {name: idx for idx, name in enumerate(clean_names)}
        col_ev_map = {c.column_name: c for c in sev.columns}

        if req.request_type == InvestigationRequestType.FETCH_DISTINCT_VALUES:
            samples: dict[str, list[str]] = {}
            for col in req.columns:
                cev = col_ev_map.get(col)
                if cev is not None and cev.is_pii:
                    samples[col] = [f"[REDACTED:{cev.pii_category.value.upper()}]"]
                    continue
                idx = col_idx_map.get(col)
                if idx is None:
                    continue
                vals = []
                for row in sheet.rows[:200]:
                    if idx < len(row) and row[idx] is not None:
                        scrubbed, _ = _scrub_inline_pii(str(row[idx]).strip())
                        s_short = scrubbed[:64]
                        if s_short and s_short not in vals:
                            vals.append(s_short)
                        if len(vals) >= 15:
                            break
                samples[col] = vals
            findings.append({"request": req.model_dump(), "redacted_samples": samples})

        elif req.request_type == InvestigationRequestType.CHECK_DATE_ORDERING:
            sep_counts: dict[str, dict[str, int]] = {}
            for col in req.columns:
                idx = col_idx_map.get(col)
                if idx is None:
                    continue
                counts = Counter()
                for row in sheet.rows:
                    if idx < len(row) and row[idx] is not None:
                        s = str(row[idx]).strip()
                        if "-" in s:
                            counts["hyphen"] += 1
                        elif "_" in s:
                            counts["underscore"] += 1
                        else:
                            counts["none"] += 1
                sep_counts[col] = dict(counts)
            findings.append({"request": req.model_dump(), "separator_counts": sep_counts})

        elif req.request_type == InvestigationRequestType.INSPECT_OUTLIERS:
            locale_stats: dict[str, dict[str, int]] = {}
            for col in req.columns:
                cev = col_ev_map.get(col)
                if cev and cev.numeric_distribution:
                    locale_stats[col] = {
                        "dot_decimal_count": cev.numeric_distribution.locale_dot_decimal_count,
                        "comma_decimal_count": cev.numeric_distribution.locale_comma_decimal_count,
                        "ambiguous_locale": int(
                            cev.numeric_distribution.locale_dot_decimal_count > 0
                            and cev.numeric_distribution.locale_comma_decimal_count > 0
                        ),
                    }
            findings.append({"request": req.model_dump(), "locale_stats": locale_stats})

        elif req.request_type == InvestigationRequestType.CHECK_ARITHMETIC_RELATION:
            cols = [c for c in req.columns if c in col_idx_map]
            if cols and sheet.rows:
                tuples = [
                    tuple(str(r[col_idx_map[c]]).strip() if col_idx_map[c] < len(r) and r[col_idx_map[c]] is not None else None for c in cols)
                    for r in sheet.rows
                ]
                non_null_tuples = [t for t in tuples if all(v is not None for v in t)]
                findings.append(
                    {
                        "request": req.model_dump(),
                        "total_rows": len(sheet.rows),
                        "non_null_rows": len(non_null_tuples),
                        "distinct_tuples": len(set(non_null_tuples)),
                        "is_unique_key": len(non_null_tuples) == len(sheet.rows) and len(set(non_null_tuples)) == len(sheet.rows),
                    }
                )

        elif req.request_type == InvestigationRequestType.CHECK_COLUMN_OVERLAP:
            findings.append(
                {
                    "request": req.model_dump(),
                    "cross_sheet_overlaps": [
                        o.model_dump()
                        for o in evidence.cross_sheet_overlaps
                        if o.source_sheet == req.sheet_id or o.target_sheet == req.sheet_id
                    ],
                    "functional_dependencies": [fd.model_dump() for fd in sev.functional_dependencies],
                }
            )

    return findings


def _decide_column_from_evidence(
    sheet: SheetEvidenceProfile,
    col: ColumnEvidenceProfile,
    *,
    all_columns: list[ColumnEvidenceProfile],
) -> ColumnCleaningDecision:
    """Evidence-driven fallback decision for a single column (no hardcoded column-name lists)."""
    if col.is_pii:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.PII,
            inferred_meaning=f"Detected PII ({col.pii_category.value}) from value/header evidence.",
            supporting_evidence=[f"pii_category={col.pii_category.value}"],
            confidence=0.95,
            selected_operator="noop_retain_raw",
            parameters={},
            validation_requirements=["non_destructive"],
            abstain_or_review=False,
        )

    ratios = {h.pattern_name: h.match_ratio for h in col.pattern_evidence}
    top_pattern = col.pattern_evidence[0].pattern_name if col.pattern_evidence else None
    top_ratio = col.pattern_evidence[0].match_ratio if col.pattern_evidence else 0.0

    # 1. Measurement with embedded or discovered unit tokens
    if col.discovered_unit_tokens and ratios.get("number_with_trailing_unit", 0.0) >= 0.3:
        # Check if an adjacent low-cardinality 2-5 letter token column exists as unit companion
        unit_companion = next(
            (
                other.column_name
                for other in all_columns
                if other.column_name != col.column_name
                and not other.is_pii
                and other.distinct_count <= 8
                and any(
                    p.pattern_name == "three_letter_token_candidate" and p.match_ratio >= 0.5
                    for p in other.pattern_evidence
                )
            ),
            None,
        )
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.MEASUREMENT_WITH_UNIT,
            inferred_meaning=f"Numeric measurement with unit tokens {col.discovered_unit_tokens[:4]}.",
            supporting_evidence=[f"number_with_trailing_unit={ratios.get('number_with_trailing_unit', 0.0)}"],
            confidence=0.85,
            selected_operator="parse_measurement_with_unit",
            parameters={"separate_unit_column": unit_companion, "canonical_unit": "kg"},
            validation_requirements=["unit_consistency"],
        )

    # 2. Validated ISO currency code column
    if col.validated_iso_currencies and ratios.get("three_letter_token_candidate", 0.0) >= 0.4:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.CURRENCY_CODE,
            inferred_meaning=f"Currency code column containing ISO codes {col.validated_iso_currencies[:5]}.",
            supporting_evidence=[f"validated_iso_currencies={col.validated_iso_currencies[:5]}"],
            confidence=0.88,
            selected_operator="normalize_currency_code",
            parameters={},
            validation_requirements=["iso_4217_or_flagged"],
        )

    # 3. Percentage / ratio
    pct_ratio = max(ratios.get("percent_suffix", 0.0), ratios.get("percentage_token", 0.0))
    if pct_ratio >= 0.25:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.RATIO_OR_PERCENTAGE,
            inferred_meaning="Ratio or percentage values detected from '%' suffix pattern.",
            supporting_evidence=[f"percent_suffix={pct_ratio}"],
            confidence=0.85,
            selected_operator="parse_ratio_or_percentage",
            parameters={"whole_number_is_percent": False},
            validation_requirements=["range_0_to_1"],
        )

    # 4. Boolean tokens
    if ratios.get("boolean_token", 0.0) >= 0.6:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.BOOLEAN,
            inferred_meaning="Boolean flag inferred from explicit true/false/yes/no/active tokens.",
            supporting_evidence=[f"boolean_token={ratios['boolean_token']}"],
            confidence=0.90,
            selected_operator="normalize_boolean",
            parameters={},
            validation_requirements=["strict_boolean_tokens"],
        )

    # 5. Temporal date or period
    temporal_ratio = max(
        ratios.get("native_temporal", 0.0),
        ratios.get("temporal_iso", 0.0),
        ratios.get("temporal_slash_date", 0.0),
        ratios.get("temporal_text_month_date", 0.0),
    )
    if temporal_ratio >= 0.5:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.TEMPORAL_DATE,
            inferred_meaning="Calendar date or timestamp column inferred from temporal patterns.",
            supporting_evidence=[f"temporal_match_ratio={temporal_ratio}"],
            confidence=0.88,
            selected_operator="parse_temporal_or_period",
            parameters={"preserve_granularity": True},
            validation_requirements=["preserve_granularity"],
        )
    if ratios.get("temporal_monthly_period", 0.0) >= 0.5:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.TEMPORAL_PERIOD,
            inferred_meaning="Monthly reporting period column.",
            supporting_evidence=[f"temporal_monthly_period={ratios['temporal_monthly_period']}"],
            confidence=0.88,
            selected_operator="parse_temporal_or_period",
            parameters={"preserve_granularity": True},
            validation_requirements=["preserve_granularity"],
        )

    # 6. Structured identifier (alphanumeric code pattern or candidate key)
    if ratios.get("alphanumeric_code", 0.0) >= 0.6 or (
        col.is_candidate_key and not col.numeric_distribution
    ):
        role = SemanticRole.IDENTIFIER
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=role,
            inferred_meaning="Entity or transaction identifier inferred from alphanumeric pattern/uniqueness.",
            supporting_evidence=[
                f"alphanumeric_code={ratios.get('alphanumeric_code', 0.0)}",
                f"is_candidate_key={col.is_candidate_key}",
            ],
            confidence=0.85,
            selected_operator="normalize_identifier",
            parameters={},
            validation_requirements=["no_new_nulls", "collision_check"],
        )

    # 7. Monetary or numeric measure
    if ratios.get("currency_symbol_amount", 0.0) >= 0.3 or ratios.get("accounting_negative", 0.0) >= 0.1:
        decimal_sep = "," if (col.numeric_distribution and col.numeric_distribution.locale_comma_decimal_count > col.numeric_distribution.locale_dot_decimal_count) else "."
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.MONETARY_AMOUNT,
            inferred_meaning="Monetary amount inferred from currency symbol or accounting negative pattern.",
            supporting_evidence=[f"top_pattern={top_pattern}:{top_ratio}"],
            confidence=0.86,
            selected_operator="coerce_numeric_or_financial",
            parameters={"allow_negative": True, "decimal_separator": decimal_sep},
            validation_requirements=["numeric_sign_check"],
        )

    if col.numeric_distribution is not None and ratios.get("numeric_plain", 0.0) >= 0.5:
        decimal_sep = "," if col.numeric_distribution.locale_comma_decimal_count > col.numeric_distribution.locale_dot_decimal_count else "."
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.NUMERIC_MEASURE,
            inferred_meaning="Quantitative numeric measure inferred from numeric distribution.",
            supporting_evidence=[f"numeric_plain={ratios.get('numeric_plain', 0.0)}"],
            confidence=0.85,
            selected_operator="coerce_numeric_or_financial",
            parameters={"allow_negative": True, "decimal_separator": decimal_sep},
            validation_requirements=["numeric_sign_check"],
        )

    # 8. Categorical vs Free Text / Unknown
    if col.cardinality_ratio <= 0.35 and col.distinct_count >= 2:
        return ColumnCleaningDecision(
            sheet_id=sheet.sheet_id,
            column_name=col.column_name,
            semantic_role=SemanticRole.CATEGORICAL,
            inferred_meaning="Low-cardinality categorical attribute inferred from cardinality ratio.",
            supporting_evidence=[f"cardinality_ratio={col.cardinality_ratio}", f"distinct={col.distinct_count}"],
            confidence=0.78,
            selected_operator="normalize_categorical",
            parameters={"domain": "generic"},
            validation_requirements=["preserve_unknown_categories"],
        )

        # Low-confidence or unstructured columns must set abstain_or_review=True
    is_low_conf = True
    return ColumnCleaningDecision(
        sheet_id=sheet.sheet_id,
        column_name=col.column_name,
        semantic_role=SemanticRole.FREE_TEXT if col.distinct_count > 10 else SemanticRole.UNKNOWN,
        inferred_meaning="Unstructured text or low-evidence column; retained safely without mutation.",
        supporting_evidence=[f"cardinality_ratio={col.cardinality_ratio}"],
        confidence=0.65,
        selected_operator=None,
        parameters={},
        validation_requirements=[],
        abstain_or_review=is_low_conf,
        review_reason="High-cardinality text or insufficient pattern evidence." if col.contradictions else "Insufficient pattern evidence; retained raw.",
    )


def build_evidence_driven_fallback_plan(
    evidence: BatchEvidenceProfile,
    semantic_context: BatchSemanticUnderstanding | None = None,
    relationship_graph: CanonicalRelationshipGraph | None = None,
) -> CleaningPlan:
    """Construct a valid CleaningPlan from BatchEvidenceProfile and optional SemanticUnderstanding."""
    col_decisions: list[ColumnCleaningDecision] = []
    table_decisions: list[TableCleaningDecision] = []
    cross_rules: list[CrossTableRule] = []
    sem_tables = {t.sheet_id: t for t in semantic_context.tables} if semantic_context else {}

    for sheet in evidence.sheets:
        t_sem = sem_tables.get(sheet.sheet_id)
        c_sem_map = {c.column_name: c for c in t_sem.columns} if t_sem else {}
        for col in sheet.columns:
            dec = _decide_column_from_evidence(sheet, col, all_columns=sheet.columns)
            c_sem = c_sem_map.get(col.column_name)
            if c_sem is not None and c_sem.inference.unresolved and not dec.abstain_or_review:
                dec.abstain_or_review = True
                dec.review_reason = c_sem.inference.abstention_reason or "Semantic understanding unresolved."
            col_decisions.append(dec)

        # Select business key from non-PII, non-measure candidate keys (or composite keys)
        col_dec_for_sheet = {
            d.column_name: d for d in col_decisions if d.sheet_id == sheet.sheet_id
        }
        col_ev_for_sheet = {c.column_name: c for c in sheet.columns}
        eligible_keys: list[tuple[int, str]] = []
        for ck in sheet.candidate_keys:
            cev = col_ev_for_sheet.get(ck)
            cdec = col_dec_for_sheet.get(ck)
            if cev and cev.is_pii:
                continue
            if cdec and cdec.semantic_role in (
                SemanticRole.MONETARY_AMOUNT,
                SemanticRole.NUMERIC_MEASURE,
                SemanticRole.RATIO_OR_PERCENTAGE,
                SemanticRole.TEMPORAL_DATE,
                SemanticRole.FREE_TEXT,
            ):
                continue
            score = 2 if (cdec and cdec.semantic_role == SemanticRole.IDENTIFIER) else 1
            eligible_keys.append((score, ck))

        eligible_keys.sort(key=lambda item: -item[0])
        if t_sem is not None and t_sem.inference.unresolved:
            bk = []
            grain = "unresolved"
        elif t_sem is not None and t_sem.primary_grain.key_columns:
            bk = list(t_sem.primary_grain.key_columns)
            grain = t_sem.primary_grain.grain_description
        elif eligible_keys:
            bk = [eligible_keys[0][1]]
            if len(eligible_keys) > 1:
                all_k = [k for _, k in eligible_keys]
                grain = f"One row per {bk[0]} (ambiguous candidate keys: {all_k} — requires domain confirmation)"
            else:
                grain = f"One row per {bk[0]}"
        elif sheet.composite_candidate_keys:
            bk = sheet.composite_candidate_keys[0].columns
            grain = f"One row per ({', '.join(bk)})"
        else:
            bk = []
            grain = f"Row-level grain (no reliable business key detected in {sheet.sheet_name})"

        table_decisions.append(
            TableCleaningDecision(
                sheet_id=sheet.sheet_id,
                entity_name=sheet.sheet_name,
                grain_description=grain,
                business_key_columns=bk,
                deduplication_policy="remove_exact_flag_key_conflicts" if bk else "remove_exact_only",
            )
        )

    if relationship_graph is not None:
        for edge in relationship_graph.edges:
            if edge.validation_status == ValidationStatusGraph.VALIDATED and edge.safe_for_downstream:
                cross_rules.append(
                    CrossTableRule(
                        rule_type=CrossTableRuleType.FK_REFERENCE,
                        source_sheet=edge.source_sheet,
                        source_columns=edge.source_columns,
                        target_sheet=edge.target_sheet,
                        target_columns=edge.target_columns,
                        expression_hint="; ".join(edge.evidence[:3]),
                        confidence=edge.confidence,
                    )
                )
    else:
        for ov in evidence.cross_sheet_overlaps:
            if ov.likely_relationship_kind == "fk_candidate" and ov.evidence_confidence >= 0.70:
                cross_rules.append(
                    CrossTableRule(
                        rule_type=CrossTableRuleType.FK_REFERENCE,
                        source_sheet=ov.source_sheet,
                        source_columns=[ov.source_column],
                        target_sheet=ov.target_sheet,
                        target_columns=[ov.target_column],
                        expression_hint=(
                            f"Overlap={ov.overlap_ratio}, target_unique={ov.target_is_unique}, "
                            f"signals={ov.relationship_signals}"
                        ),
                        confidence=ov.evidence_confidence,
                    )
                )

    plan = CleaningPlan(
        profile_version=evidence.profile_version,
        planner_model="evidence_driven_deterministic_fallback",
        domain_summary="Autonomously inferred cleaning plan from domain-agnostic evidence profile.",
        column_decisions=col_decisions,
        table_decisions=table_decisions,
        cross_table_rules=cross_rules,
    )
    errors = default_operator_registry.validate_plan(plan, evidence)
    plan.validation_errors = errors
    plan.validation_passed = len(errors) == 0
    return plan


async def run_cleaning_planner(
    evidence: BatchEvidenceProfile,
    sheets: list[ParsedSheet],
    *,
    semantic_context: BatchSemanticUnderstanding | None = None,
    relationship_graph: CanonicalRelationshipGraph | None = None,
    use_llm: bool = True,
    max_iterations: int = 2,
) -> CleaningPlan:
    """Run AI Cleaning Planner with bounded investigation loop & OperatorRegistry validation."""
    if not use_llm:
        return build_evidence_driven_fallback_plan(
            evidence,
            semantic_context=semantic_context,
            relationship_graph=relationship_graph,
        )

    sheets_by_id = {s.sheet_id: s for s in sheets}
    operator_catalog = default_operator_registry.describe_for_planner()
    evidence_payload = evidence.model_dump(mode="json")

    system_prompt = """
    You are a Principal Autonomous Data Analyst creating a CleaningPlan from a Zero-PII BatchEvidenceProfile.

    RULES:
    1. Rely on measured value patterns, distributions, cardinality, composite keys, functional dependencies,
       and cross-sheet overlap evidence — NEVER rely solely on column names.
    2. For each column in every sheet, emit exactly one ColumnCleaningDecision.
       - You may only select operators from the provided `OPERATOR_CATALOG` and MUST obey their parameter schemas
         and `supported_semantic_roles`.
       - If evidence is ambiguous or confidence < 0.70, set `abstain_or_review=True` and you may omit
         `selected_operator` (set to null) instead of guessing.
       - `SemanticRole.UNKNOWN` is a valid outcome when evidence is insufficient.
    3. For each sheet, emit one TableCleaningDecision specifying `entity_name`, `grain_description`,
       and `business_key_columns` using candidate_keys or composite_candidate_keys (NEVER assume a non-unique
       FK column is the table's key).
    4. If you need more evidence before committing, populate `investigation_requests` (bounded types only).
    5. `profile_version` MUST match the input `profile_version`.
    """

    investigation_history: list[dict[str, Any]] = []
    validation_feedback: list[str] = []

    for iteration in range(1, max_iterations + 1):
        human_payload = {
            "iteration": iteration,
            "profile_version": evidence.profile_version,
            "operator_catalog": operator_catalog,
            "semantic_understanding": semantic_context.model_dump(mode="json") if semantic_context else None,
            "relationship_graph": relationship_graph.model_dump(mode="json") if relationship_graph else None,
            "evidence_profile": evidence_payload,
            "investigation_findings": investigation_history,
            "previous_validation_errors": validation_feedback,
        }
        try:
            plan: CleaningPlan = await _planner_llm.ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=json.dumps(human_payload)),
                ]
            )
            plan.investigation_iteration = iteration
            plan.profile_version = evidence.profile_version

            errors = default_operator_registry.validate_plan(plan, evidence)
            if errors:
                validation_feedback = errors
                logger.warning(
                    "cleaning_plan_validation_failed",
                    iteration=iteration,
                    errors=errors,
                )
                continue

            if plan.investigation_requests and iteration < max_iterations:
                findings = _fulfill_investigation_requests(
                    plan.investigation_requests, sheets_by_id, evidence
                )
                investigation_history.extend(findings)
                continue

            plan.validation_passed = True
            plan.validation_errors = []
            return plan
        except Exception as exc:
            logger.warning("cleaning_planner_llm_failed", iteration=iteration, error=str(exc))
            break

    logger.info("cleaning_planner_using_evidence_fallback")
    return build_evidence_driven_fallback_plan(
        evidence,
        semantic_context=semantic_context,
        relationship_graph=relationship_graph,
    )
