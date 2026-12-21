from __future__ import annotations

import re
from collections import defaultdict
from difflib import SequenceMatcher
from hashlib import sha256
from typing import Sequence

from app.schemas.canonical_table import TabularSource

from app.schemas.cleaning_plan import BatchEvidenceProfile, SheetEvidenceProfile
from app.schemas.relationship_graph import (
    BridgeTableSpec,
    CanonicalRelationshipGraph,
    EntityMatchCandidate,
    EntityResolutionCoverage,
    ForeignKeyCandidate,
    GraphRelationshipEdge,
    GraphTableNode,
    RelationshipCardinality,
    RelationshipType,
    ResolvedKeySpec,
    ValidationStatusGraph,
)
from app.schemas.semantic_understanding import (
    BatchSemanticUnderstanding,
    BusinessRole,
    TableKind,
    TableSemanticUnderstanding,
)
from app.services.ingestion.cleaner import sanitize_identifier
from app.services.ingestion.evidence_profiler import _normalize_raw_token, _scrub_inline_pii

_CORP_NOISE_TOKENS = frozenset({"ltd", "limited", "pvt", "inc", "corp", "co", "llc", "llp", "company"})
_KEY_ELIGIBLE_ROLES = frozenset({BusinessRole.IDENTIFIER, BusinessRole.FOREIGN_KEY, BusinessRole.TIMESTAMP})


def _edge_id(src_s: str, src_c: list[str], tgt_s: str, tgt_c: list[str]) -> str:
    raw = f"{src_s}:{'+'.join(src_c)}->{tgt_s}:{'+'.join(tgt_c)}"
    return f"edge_{sha256(raw.encode('utf-8')).hexdigest()[:12]}"


# ---------------------------------------------------------------------------
# 2.2.1 Primary & Composite Key Intelligence
# ---------------------------------------------------------------------------
def resolve_table_keys(
    evidence: BatchEvidenceProfile,
    semantic: BatchSemanticUnderstanding,
) -> dict[str, ResolvedKeySpec]:
    """Resolve actual row identifier per table using Phase 2.1 grain, uniqueness, nullability, FDs, and roles."""
    ev_map = {s.sheet_id: s for s in evidence.sheets}
    resolved: dict[str, ResolvedKeySpec] = {}

    for t_sem in semantic.tables:
        sev = ev_map.get(t_sem.sheet_id)
        if sev is None:
            continue
        col_ev_map = {c.column_name: c for c in sev.columns}
        col_sem_map = {c.column_name: c for c in t_sem.columns}

        grain_keys = list(t_sem.primary_grain.key_columns)
        supporting = list(t_sem.primary_grain.supporting_evidence)
        contradicting = list(t_sem.primary_grain.contradicting_evidence)

        # Verify uniqueness & nullability against EvidenceProfiler
        if grain_keys and len(grain_keys) == 1:
            k = grain_keys[0]
            null_free = col_ev_map[k].null_count == 0 if k in col_ev_map else False
            uniq = k in sev.candidate_keys
            is_comp = False
        elif len(grain_keys) > 1:
            null_free = all(
                k in col_ev_map and col_ev_map[k].null_count == 0
                for k in grain_keys
            )
            uniq = any(set(ck.columns) == set(grain_keys) for ck in sev.composite_candidate_keys)
            is_comp = True
        else:
            null_free = False
            uniq = False
            is_comp = False

        # Fallback check: if Phase 2.1 didn't pick composite key, check composite_candidate_keys with IDENTIFIER/FK roles
        if not uniq and sev.composite_candidate_keys:
            for ck in sev.composite_candidate_keys:
                roles_ok = all(
                    c in col_sem_map and col_sem_map[c].business_role in _KEY_ELIGIBLE_ROLES
                    for c in ck.columns
                )
                if roles_ok:
                    grain_keys = list(ck.columns)
                    is_comp = True
                    uniq = True
                    null_free = all(
                        c in col_ev_map and col_ev_map[c].null_count == 0
                        for c in ck.columns
                    )
                    supporting.append(f"composite_candidate_key_verified={ck.columns}")
                    break

        # Verify FD consistency: if single key, confirm non-key attributes are functionally dependent or unique
        if uniq and len(grain_keys) == 1 and sev.functional_dependencies:
            supporting.append(f"fd_count_in_sheet={len(sev.functional_dependencies)}")

        surrogate_needed = not (uniq and null_free) or t_sem.inference.unresolved
        if surrogate_needed:
            contradicting.append("no_verified_null_free_natural_or_composite_key")

        conf = t_sem.primary_grain.confidence if (uniq and null_free) else min(0.55, t_sem.primary_grain.confidence)
        resolved[t_sem.sheet_id] = ResolvedKeySpec(
            sheet_id=t_sem.sheet_id,
            primary_key_columns=grain_keys if (uniq and null_free) else [],
            is_composite=is_comp if (uniq and null_free) else False,
            is_surrogate_needed=surrogate_needed,
            uniqueness_verified=uniq,
            null_free=null_free,
            supporting_evidence=list(dict.fromkeys(supporting)),
            contradicting_evidence=list(dict.fromkeys(contradicting)),
            confidence=round(conf, 4),
        )

    return resolved


# ---------------------------------------------------------------------------
# 2.2.2 & 2.2.3 Foreign-Key Discovery & Cardinality Inference
# ---------------------------------------------------------------------------
def discover_foreign_keys_and_cardinality(
    evidence: BatchEvidenceProfile,
    semantic: BatchSemanticUnderstanding,
    resolved_keys: dict[str, ResolvedKeySpec],
    sheets: Sequence[TabularSource] | None = None,
) -> list[ForeignKeyCandidate]:
    """Discover single & composite FKs (even across differing column names) & infer cardinality."""
    t_sem_map = {t.sheet_id: t for t in semantic.tables}
    candidates: list[ForeignKeyCandidate] = []
    seen: set[tuple[str, tuple[str, ...], str, tuple[str, ...]]] = set()
    pair_overlaps: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)  # (src_s, tgt_s) -> {tgt_col: src_col}

    for ov in evidence.cross_sheet_overlaps:
        key = (ov.source_sheet, (ov.source_column,), ov.target_sheet, (ov.target_column,))
        if key in seen:
            continue
        seen.add(key)

        src_t = t_sem_map.get(ov.source_sheet)
        tgt_t = t_sem_map.get(ov.target_sheet)
        if src_t is None or tgt_t is None:
            continue

        src_c = next((c for c in src_t.columns if c.column_name == ov.source_column), None)
        tgt_c = next((c for c in tgt_t.columns if c.column_name == ov.target_column), None)
        if src_c is None or tgt_c is None:
            continue

        # Record potential component mapping for composite-key targets before non-FK filter
        tgt_rk = resolved_keys.get(ov.target_sheet)
        if (
            tgt_rk
            and tgt_rk.is_composite
            and ov.target_column in tgt_rk.primary_key_columns
            and ov.physical_type_compatible
            and tgt_c.business_role in _KEY_ELIGIBLE_ROLES
        ):
            pair_overlaps[(ov.source_sheet, ov.target_sheet)][ov.target_column] = ov.source_column

        # Never link measures, timestamps, booleans, or PII as standalone single-column FKs
        non_fk_roles = {BusinessRole.MEASURE, BusinessRole.DERIVED_METRIC, BusinessRole.TIMESTAMP, BusinessRole.STATUS, BusinessRole.PII}
        if src_c.business_role in non_fk_roles or tgt_c.business_role in non_fk_roles:
            continue

        # Skip pure low-cardinality shared categories (e.g. country <-> country)
        if src_c.business_role == BusinessRole.CATEGORY and tgt_c.business_role == BusinessRole.CATEGORY and not ov.target_is_unique:
            continue

        tgt_is_pk = ov.target_is_unique or (tgt_rk is not None and ov.target_column in tgt_rk.primary_key_columns and not tgt_rk.is_composite)
        src_is_pk = ov.source_is_unique

        if not ov.physical_type_compatible:
            alignment = "conflicting"
        elif src_c.business_role in (BusinessRole.IDENTIFIER, BusinessRole.FOREIGN_KEY) and tgt_c.business_role in (BusinessRole.IDENTIFIER, BusinessRole.FOREIGN_KEY):
            alignment = "aligned"
        else:
            alignment = "weak"

        if src_is_pk and tgt_is_pk:
            cardinality = RelationshipCardinality.ONE_TO_ONE
        elif not src_is_pk and tgt_is_pk:
            cardinality = RelationshipCardinality.MANY_TO_ONE
        elif src_is_pk and not tgt_is_pk:
            cardinality = RelationshipCardinality.ONE_TO_MANY
        else:
            cardinality = RelationshipCardinality.MANY_TO_MANY

        orphan_cnt = int(round(ov.distinct_source * (1.0 - ov.overlap_ratio)))
        ev_notes = [
            f"overlap_ratio={ov.overlap_ratio}",
            f"target_is_unique={tgt_is_pk}",
            f"semantic_roles={src_c.business_role.value}->{tgt_c.business_role.value}",
            *ov.relationship_signals,
        ]
        if ov.source_column != ov.target_column:
            ev_notes.append(f"cross_name_match:{ov.source_column}->{ov.target_column}")

        conf = ov.evidence_confidence
        if alignment == "aligned" and tgt_is_pk and ov.physical_type_compatible:
            conf = min(0.98, round(conf + 0.08, 4))
        elif alignment != "aligned" or not tgt_is_pk:
            conf = round(conf * 0.70, 4)

        is_speculative = (
            not ov.physical_type_compatible
            or not tgt_is_pk
            or ov.overlap_ratio < 0.75
            or alignment != "aligned"
        )

        # Only keep meaningful FK/join candidates (skip weak coincidental low-overlap pairs)
        if not tgt_is_pk and ov.overlap_ratio < 0.80:
            continue

        candidates.append(
            ForeignKeyCandidate(
                source_sheet=ov.source_sheet,
                source_columns=[ov.source_column],
                target_sheet=ov.target_sheet,
                target_columns=[ov.target_column],
                cardinality=cardinality,
                value_overlap_ratio=ov.overlap_ratio,
                reverse_overlap_ratio=ov.reverse_overlap_ratio,
                type_compatible=ov.physical_type_compatible,
                target_is_unique=tgt_is_pk,
                source_null_ratio=ov.null_ratio_source,
                target_null_ratio=ov.null_ratio_target,
                referential_integrity_ratio=ov.overlap_ratio,
                orphan_count=orphan_cnt,
                semantic_alignment=alignment,
                evidence=ev_notes,
                confidence=conf,
                is_speculative=is_speculative,
            )
        )

    # Composite Foreign-Key Discovery for composite-PK targets
    sheet_map = {s.sheet_id: s for s in (sheets or [])}
    for (src_s, tgt_s), col_map in pair_overlaps.items():
        tgt_rk = resolved_keys.get(tgt_s)
        if tgt_rk is None or not tgt_rk.is_composite or not tgt_rk.primary_key_columns:
            continue
        if not all(pk_c in col_map for pk_c in tgt_rk.primary_key_columns):
            continue
        tgt_cols = list(tgt_rk.primary_key_columns)
        src_cols = [col_map[pk_c] for pk_c in tgt_cols]
        ckey = (src_s, tuple(src_cols), tgt_s, tuple(tgt_cols))
        if ckey in seen:
            continue
        seen.add(ckey)

        src_sheet, tgt_sheet = sheet_map.get(src_s), sheet_map.get(tgt_s)
        null_comp_rows = 0
        if src_sheet and tgt_sheet:
            def _tuples_and_nulls(sh: TabularSource, cols: list[str]) -> tuple[list[tuple[str, ...]], int]:
                seen_n: set[str] = set()
                cnames = [sanitize_identifier(h, seen_n) for h in sh.headers]
                idx_m = {n: i for i, n in enumerate(cnames)}
                if not all(c in idx_m for c in cols):
                    return [], 0
                out = []
                partial_nulls = 0
                for row in sh.rows:
                    vals = [_normalize_raw_token(row[idx_m[c]] if idx_m[c] < len(row) else None) for c in cols]
                    if all(v is not None for v in vals):
                        out.append(tuple(str(v).strip().lower() for v in vals))
                    elif any(v is not None for v in vals):
                        partial_nulls += 1
                return out, partial_nulls

            src_t, null_comp_rows = _tuples_and_nulls(src_sheet, src_cols)
            tgt_t_list, _ = _tuples_and_nulls(tgt_sheet, tgt_cols)
            tgt_t = set(tgt_t_list)
            if not src_t or not tgt_t:
                continue
            src_set = set(src_t)
            matched = len(src_set & tgt_t)
            ri_ratio = round(matched / len(src_set), 4)
            orphans = len(src_set - tgt_t)
            src_unique = len(src_set) == len(src_t) and null_comp_rows == 0
            tgt_unique = len(tgt_t) == len(tgt_t_list)
        else:
            ri_ratio = 0.85
            orphans = 0
            src_unique = False
            tgt_unique = True

        if ri_ratio < 0.50:
            continue
        if src_unique and tgt_unique:
            card = RelationshipCardinality.ONE_TO_ONE
        elif not src_unique and tgt_unique:
            card = RelationshipCardinality.MANY_TO_ONE
        elif src_unique and not tgt_unique:
            card = RelationshipCardinality.ONE_TO_MANY
        else:
            card = RelationshipCardinality.MANY_TO_MANY
        candidates.append(
            ForeignKeyCandidate(
                source_sheet=src_s,
                source_columns=src_cols,
                target_sheet=tgt_s,
                target_columns=tgt_cols,
                cardinality=card,
                value_overlap_ratio=ri_ratio,
                reverse_overlap_ratio=round(matched / len(tgt_t), 4) if (src_sheet and tgt_sheet and tgt_t) else 0.0,
                type_compatible=True,
                target_is_unique=tgt_unique,
                referential_integrity_ratio=ri_ratio,
                orphan_count=orphans,
                null_component_rows=null_comp_rows,
                semantic_alignment="aligned",
                evidence=[
                    f"composite_fk_match:{src_cols}->{tgt_cols}",
                    f"tuple_referential_integrity={ri_ratio}",
                    f"null_component_rows={null_comp_rows}",
                ],
                confidence=round(min(0.96, 0.45 + 0.50 * ri_ratio - (0.15 if null_comp_rows else 0.0)), 4),
                is_speculative=ri_ratio < 0.75 or null_comp_rows > 0 or not tgt_unique,
            )
        )

    return candidates


# ---------------------------------------------------------------------------
# 2.2.4 Entity Resolution Across Tables (Never auto-merges uncertain matches)
# ---------------------------------------------------------------------------
def _normalize_entity_tokens(text: str) -> tuple[str, set[str]]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower()).strip()
    tokens = [t for t in cleaned.split() if t and t not in _CORP_NOISE_TOKENS]
    return " ".join(tokens), set(tokens)


def _label_entity_family(col_name: str) -> str:
    if any(t in col_name for t in ("product", "item", "sku", "material", "goods")):
        return "product"
    if any(t in col_name for t in ("customer", "vendor", "supplier", "party", "company", "client", "account")):
        return "party"
    return "generic"


def resolve_entities_across_tables(
    sheets: Sequence[TabularSource] | None,
    semantic: BatchSemanticUnderstanding,
) -> tuple[list[EntityMatchCandidate], EntityResolutionCoverage]:
    """Detect probable same-entity records and conflicting duplicates across compatible domains (Zero-PII)."""
    cov = EntityResolutionCoverage()
    if not sheets or len(sheets) < 2:
        return [], cov

    t_sem_map = {t.sheet_id: t for t in semantic.tables}
    sheet_records: list[tuple[str, str, str, dict[str, tuple[str, dict[str, str]]]]] = []

    for sheet in sheets:
        t_sem = t_sem_map.get(sheet.sheet_id)
        if t_sem is None or not sheet.rows:
            continue
        if len(sheet.rows) > cov.rows_per_sheet_limit:
            cov.sheets_truncated.append(sheet.sheet_id)
        seen_names: set[str] = set()
        clean_names = [sanitize_identifier(h, seen_names) for h in sheet.headers]
        col_idx = {n: i for i, n in enumerate(clean_names)}

        label_col = next(
            (
                c.column_name
                for c in t_sem.columns
                if c.business_role != BusinessRole.PII
                and c.likely_data_type == "TEXT"
                and c.column_name in col_idx
                and any(tok in c.column_name for tok in ("name", "customer", "vendor", "supplier", "party", "company", "entity", "title", "product"))
            ),
            None,
        )
        if label_col is None:
            continue

        sec_name_tokens = ("city", "country", "state", "region", "zip", "postal")
        key_cols = [
            c.column_name
            for c in t_sem.columns
            if c.column_name != label_col
            and not any(tok in c.column_name for tok in sec_name_tokens)
            and c.business_role in (BusinessRole.IDENTIFIER, BusinessRole.FOREIGN_KEY)
            and c.column_name in col_idx
        ]
        sec_cols = [
            c.column_name
            for c in t_sem.columns
            if c.column_name != label_col
            and c.column_name not in key_cols
            and c.business_role != BusinessRole.PII
            and c.column_name in col_idx
            and any(tok in c.column_name for tok in sec_name_tokens)
        ]

        l_idx = col_idx[label_col]
        rec_map: dict[str, tuple[str, dict[str, str], set[str]]] = {}
        for r_i, row in enumerate(sheet.rows[: cov.rows_per_sheet_limit]):
            raw_lbl = _normalize_raw_token(row[l_idx] if l_idx < len(row) else None)
            if raw_lbl is None:
                continue
            safe_lbl = _scrub_inline_pii(str(raw_lbl))[0][:80]
            row_keys = [
                str(_normalize_raw_token(row[col_idx[kc]] if col_idx[kc] < len(row) else None)).strip()
                for kc in key_cols
                if _normalize_raw_token(row[col_idx[kc]] if col_idx[kc] < len(row) else None) is not None
            ]
            rk = row_keys[0] if row_keys else f"row_{r_i}"
            key_set = {k.lower() for k in row_keys}
            sec_vals = {
                sc: str(_normalize_raw_token(row[col_idx[sc]] if col_idx[sc] < len(row) else None)).strip().lower()
                for sc in sec_cols
                if _normalize_raw_token(row[col_idx[sc]] if col_idx[sc] < len(row) else None) is not None
            }
            rec_map[rk] = (safe_lbl, sec_vals, key_set)
        if rec_map:
            sheet_records.append((sheet.sheet_id, t_sem.business_domain, _label_entity_family(label_col), rec_map))

    matches: list[EntityMatchCandidate] = []
    for i in range(len(sheet_records)):
        sa, dom_a, fam_a, recs_a = sheet_records[i]
        for j in range(i + 1, len(sheet_records)):
            sb, dom_b, fam_b, recs_b = sheet_records[j]
            if fam_a != "generic" and fam_b != "generic" and fam_a != fam_b:
                continue
            if dom_a not in ("general_operations", "") and dom_b not in ("general_operations", "") and dom_a != dom_b:
                continue
            for ka, (la, sec_a, keys_a) in recs_a.items():
                norm_a, toks_a = _normalize_entity_tokens(la)
                if not toks_a:
                    continue
                for kb, (lb, sec_b, keys_b) in recs_b.items():
                    norm_b, toks_b = _normalize_entity_tokens(lb)
                    if not toks_b:
                        continue
                    shared_keys = keys_a & keys_b
                    same_key = bool(shared_keys)
                    matched_key = next(iter(shared_keys)).upper() if shared_keys else ka
                    shared_toks = toks_a & toks_b
                    jaccard = len(shared_toks) / len(toks_a | toks_b)
                    containment = len(shared_toks) / min(len(toks_a), len(toks_b))
                    seq_sim = SequenceMatcher(None, norm_a, norm_b).ratio()
                    sim = round(max(jaccard, 0.5 * jaccard + 0.5 * seq_sim, 0.8 * containment if len(shared_toks) >= 2 else 0.0), 4)

                    sec_matches = [
                        f"{sk}={sec_a[sk]}"
                        for sk in (set(sec_a.keys()) & set(sec_b.keys()))
                        if sec_a[sk] == sec_b[sk]
                    ]
                    sec_conflicts = [
                        f"secondary_mismatch:{sk}('{sec_a[sk]}' vs '{sec_b[sk]}')"
                        for sk in (set(sec_a.keys()) & set(sec_b.keys()))
                        if sec_a[sk] != sec_b[sk]
                    ]

                    if same_key and norm_a != norm_b:
                        matches.append(
                            EntityMatchCandidate(
                                entity_domain=dom_a or dom_b,
                                source_sheet=sa,
                                source_record_key=ka,
                                source_display_label=la,
                                target_sheet=sb,
                                target_record_key=kb,
                                target_display_label=lb,
                                match_kind="conflicting_duplicate",
                                matching_signals=[f"same_key={ka}", f"name_similarity={sim}", *sec_matches],
                                conflicting_attributes=[f"label_mismatch:'{la}' vs '{lb}'", *sec_conflicts],
                                confidence=round(0.60 + 0.30 * sim, 4),
                                auto_merged=False,
                                requires_human_review=True,
                            )
                        )
                    elif (
                        not same_key
                        and sim >= 0.72
                        and la.lower() != lb.lower()
                        and (len(shared_toks) >= 2 or (len(shared_toks) == 1 and len(next(iter(shared_toks))) >= 5))
                    ):
                        signals = [f"shared_tokens={sorted(shared_toks)}", f"similarity={sim}"]
                        if sec_matches:
                            signals.extend(f"secondary_attribute_match:{m}" for m in sec_matches)
                        conflicts = [f"differing_surface_forms:'{la}' vs '{lb}'"]
                        if sec_conflicts:
                            conflicts.extend(sec_conflicts)
                        elif not sec_matches:
                            conflicts.append("no_corroborating_secondary_attribute")
                        boost = 0.08 if sec_matches and not sec_conflicts else (-0.10 if sec_conflicts else 0.0)
                        matches.append(
                            EntityMatchCandidate(
                                entity_domain=dom_a or dom_b,
                                source_sheet=sa,
                                source_record_key=ka,
                                source_display_label=la,
                                target_sheet=sb,
                                target_record_key=kb,
                                target_display_label=lb,
                                match_kind="fuzzy_attribute_match",
                                matching_signals=signals,
                                conflicting_attributes=conflicts,
                                confidence=round(max(0.45, min(0.93, sim + boost)), 4),
                                auto_merged=False,
                                requires_human_review=True,
                            )
                        )
                    if len(matches) >= cov.max_matches_limit:
                        cov.matches_truncated = True
                        return matches, cov
    return matches, cov


# ---------------------------------------------------------------------------
# 2.2.5 Bridge-Table & Many-to-Many Detection
# ---------------------------------------------------------------------------
def detect_bridge_tables(
    semantic: BatchSemanticUnderstanding,
    resolved_keys: dict[str, ResolvedKeySpec],
    fk_candidates: list[ForeignKeyCandidate],
) -> list[BridgeTableSpec]:
    """Detect junction/bridge tables connecting 2+ entity tables to prevent join double-counting."""
    t_sem_map = {t.sheet_id: t for t in semantic.tables}
    outgoing_fks: dict[str, list[ForeignKeyCandidate]] = defaultdict(list)
    for fk in fk_candidates:
        if fk.target_is_unique and fk.type_compatible:
            outgoing_fks[fk.source_sheet].append(fk)

    bridges: list[BridgeTableSpec] = []
    for sheet_id, fks in outgoing_fks.items():
        distinct_targets = sorted({fk.target_sheet for fk in fks})
        if len(distinct_targets) < 2:
            continue
        t_sem = t_sem_map.get(sheet_id)
        rk = resolved_keys.get(sheet_id)
        if t_sem is None or rk is None:
            continue

        fk_cols = sorted({c for fk in fks for c in fk.source_columns})
        non_fk_attrs = [
            c
            for c in t_sem.columns
            if c.column_name not in fk_cols and c.business_role not in (BusinessRole.TIMESTAMP,)
        ]
        fk_in_pk = bool(rk.primary_key_columns) and set(fk_cols).issubset(set(rk.primary_key_columns))
        if (rk.is_composite and fk_in_pk) or (len(non_fk_attrs) <= 3 and not rk.uniqueness_verified) or len(non_fk_attrs) <= 1:
            bridges.append(
                BridgeTableSpec(
                    sheet_id=sheet_id,
                    sheet_name=t_sem.sheet_name,
                    connected_sheets=distinct_targets,
                    foreign_key_columns=fk_cols,
                    composite_key_columns=rk.primary_key_columns,
                    double_counting_warning=(
                        f"'{t_sem.sheet_name}' is a many-to-many bridge between {distinct_targets}; "
                        "aggregating measures across both sides without DISTINCT or pre-aggregation causes double-counting."
                    ),
                    confidence=0.90 if (rk.is_composite and fk_in_pk) else 0.78,
                )
            )
    return bridges


# ---------------------------------------------------------------------------
# 2.2.6 Canonical Relationship Graph Builder
# ---------------------------------------------------------------------------
def build_canonical_relationship_graph(
    evidence: BatchEvidenceProfile,
    semantic: BatchSemanticUnderstanding,
    sheets: Sequence[TabularSource] | None = None,
) -> CanonicalRelationshipGraph:
    """Build the Phase 2.2 CanonicalRelationshipGraph consuming Phase 2.1 + EvidenceProfiler."""
    resolved_keys = resolve_table_keys(evidence, semantic)
    fk_candidates = discover_foreign_keys_and_cardinality(evidence, semantic, resolved_keys, sheets=sheets)
    bridges = detect_bridge_tables(semantic, resolved_keys, fk_candidates)
    entity_matches, er_coverage = resolve_entities_across_tables(sheets, semantic)

    bridge_map = {b.sheet_id: b for b in bridges}
    nodes: list[GraphTableNode] = []
    for t_sem in semantic.tables:
        rk = resolved_keys[t_sem.sheet_id]
        br = bridge_map.get(t_sem.sheet_id)
        nodes.append(
            GraphTableNode(
                sheet_id=t_sem.sheet_id,
                sheet_name=t_sem.sheet_name,
                business_domain=t_sem.business_domain,
                business_purpose=t_sem.business_purpose,
                table_kind=t_sem.table_kind.value,
                grain_description=t_sem.primary_grain.grain_description,
                resolved_key=rk,
                is_bridge_table=br is not None,
                aggregation_warning=br.double_counting_warning if br else None,
            )
        )

    t_sem_map = {t.sheet_id: t for t in semantic.tables}
    edges: list[GraphRelationshipEdge] = []
    double_counting_risks: list[str] = [b.double_counting_warning for b in bridges]

    for fk in fk_candidates:
        tgt_t = t_sem_map.get(fk.target_sheet)
        is_bridge_edge = fk.source_sheet in bridge_map
        if is_bridge_edge:
            rel_type = RelationshipType.BRIDGE_LINK
        elif fk.is_speculative:
            rel_type = RelationshipType.SPECULATIVE
        elif tgt_t and tgt_t.table_kind == TableKind.MASTER_REFERENCE:
            rel_type = RelationshipType.MASTER_DETAIL
        else:
            rel_type = RelationshipType.FOREIGN_KEY

        if not fk.type_compatible or fk.semantic_alignment == "conflicting":
            val_status = ValidationStatusGraph.CONFLICTING
            safe = False
        elif fk.is_speculative:
            val_status = ValidationStatusGraph.SPECULATIVE
            safe = False
        elif fk.cardinality == RelationshipCardinality.MANY_TO_MANY:
            val_status = ValidationStatusGraph.UNSAFE_FOR_JOIN
            safe = False
            double_counting_risks.append(
                f"Many-to-many edge {fk.source_sheet}.{fk.source_columns} <-> {fk.target_sheet}.{fk.target_columns} risks fan-out double counting."
            )
        else:
            val_status = ValidationStatusGraph.VALIDATED
            safe = True

        edges.append(
            GraphRelationshipEdge(
                edge_id=_edge_id(fk.source_sheet, fk.source_columns, fk.target_sheet, fk.target_columns),
                source_sheet=fk.source_sheet,
                source_columns=fk.source_columns,
                target_sheet=fk.target_sheet,
                target_columns=fk.target_columns,
                relationship_type=rel_type,
                cardinality=fk.cardinality,
                evidence=fk.evidence,
                confidence=fk.confidence,
                validation_status=val_status,
                safe_for_downstream=safe,
                double_counting_risk=(
                    is_bridge_edge or fk.cardinality == RelationshipCardinality.MANY_TO_MANY
                ),
            )
        )

    # Deduplicate redundant target-column aliases (e.g. source_object_id vs name vs attr_name)
    _ALIAS_PRIORITY = {"source_object_id": 0, "guid": 1, "name": 2, "attr_name": 3}
    deduped: dict[tuple[str, tuple[str, ...], str], GraphRelationshipEdge] = {}
    for e in edges:
        key = (e.source_sheet, tuple(e.source_columns), e.target_sheet)
        prev = deduped.get(key)
        if prev is None:
            deduped[key] = e
        else:
            p_new = _ALIAS_PRIORITY.get(e.target_columns[0], 99) if len(e.target_columns) == 1 else 50
            p_old = _ALIAS_PRIORITY.get(prev.target_columns[0], 99) if len(prev.target_columns) == 1 else 50
            if (e.safe_for_downstream and not prev.safe_for_downstream) or (p_new < p_old):
                deduped[key] = e
    edges = list(deduped.values())

    return CanonicalRelationshipGraph(
        semantic_version=semantic.semantic_version,
        nodes=nodes,
        edges=edges,
        bridge_tables=bridges,
        entity_matches=entity_matches,
        entity_resolution_coverage=er_coverage,
        double_counting_risks=list(dict.fromkeys(double_counting_risks)),
    )


def format_relationship_graph_for_analytics(graph: CanonicalRelationshipGraph) -> str:
    """Render CanonicalRelationshipGraph join-safety & double-counting rules for Dashboard & NL-SQL agents."""
    node_names = {n.sheet_id: n.sheet_name for n in graph.nodes}
    lines = ["\n=== CANONICAL RELATIONSHIP GRAPH (PHASE 2.2 JOIN GOVERNANCE) ==="]
    safe_edges = [e for e in graph.edges if e.safe_for_downstream and e.validation_status == ValidationStatusGraph.VALIDATED]
    unsafe_edges = [e for e in graph.edges if not e.safe_for_downstream]

    if safe_edges:
        lines.append("SAFE JOIN PATHS (VALIDATED):")
        for e in safe_edges:
            lines.append(
                f"  - {node_names.get(e.source_sheet, e.source_sheet)}.{e.source_columns} "
                f"-> {node_names.get(e.target_sheet, e.target_sheet)}.{e.target_columns} "
                f"({e.cardinality.value}, confidence={e.confidence})"
            )
    if unsafe_edges:
        lines.append("UNSAFE / BLOCKED JOINS (DO NOT AUTO-JOIN):")
        for e in unsafe_edges:
            lines.append(
                f"  - {node_names.get(e.source_sheet, e.source_sheet)}.{e.source_columns} "
                f"-> {node_names.get(e.target_sheet, e.target_sheet)}.{e.target_columns} "
                f"[status={e.validation_status.value}, cardinality={e.cardinality.value}]"
            )
    if graph.double_counting_risks:
        lines.append("DOUBLE-COUNTING & BRIDGE WARNINGS (USE COUNT(DISTINCT ...) OR PRE-AGGREGATE):")
        for risk in graph.double_counting_risks:
            lines.append(f"  - {risk}")
    return "\n".join(lines)
