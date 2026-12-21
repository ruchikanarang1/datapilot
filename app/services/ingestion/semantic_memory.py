from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.engine import app_engine
from app.schemas.business_rules import BatchBusinessRulesAndMetrics
from app.schemas.cleaning_plan import BatchEvidenceProfile
from app.schemas.ingestion import ETLReport
from app.schemas.relationship_graph import (
    CanonicalRelationshipGraph,
    EntityMatchCandidate,
    ValidationStatusGraph,
)
from app.schemas.semantic_memory import (
    ConfirmedGrainEntry,
    CurrencyAliasEntry,
    EntityDecisionEntry,
    PendingReviewItem,
    PendingReviewQueue,
    PersistenceStatus,
    ReviewItemKind,
    ReviewResolutionAction,
    ReviewResolutionRequest,
    SemanticMemorySnapshot,
)
from app.schemas.semantic_understanding import BatchSemanticUnderstanding, BusinessRole
from app.services.ingestion.evidence_profiler import _ISO_4217_REF

logger = structlog.get_logger(__name__)

_ALLOWED_ACTIONS: dict[ReviewItemKind, tuple[ReviewResolutionAction, ...]] = {
    ReviewItemKind.SPECULATIVE_FK: (ReviewResolutionAction.APPROVE, ReviewResolutionAction.REJECT),
    ReviewItemKind.ENTITY_MATCH: (ReviewResolutionAction.APPROVE, ReviewResolutionAction.REJECT),
    ReviewItemKind.CURRENCY_ALIAS: (ReviewResolutionAction.SET_VALUE,),
    ReviewItemKind.UNRESOLVED_GRAIN: (ReviewResolutionAction.SET_VALUE,),
    ReviewItemKind.AMBIGUOUS_COLUMN: (ReviewResolutionAction.SET_VALUE,),
}


def _item_id(*parts: str) -> str:
    return f"rev_{sha256('|'.join(parts).encode('utf-8')).hexdigest()[:12]}"


def compute_sheet_schema_fingerprint(column_names: list[str]) -> str:
    return sha256("|".join(sorted(column_names)).encode("utf-8")).hexdigest()[:16]


def entity_pair_key(dataset_slug: str, m: EntityMatchCandidate) -> str:
    return (
        f"{dataset_slug}|{m.entity_domain}|"
        f"{m.source_sheet}:{m.source_record_key}->{m.target_sheet}:{m.target_record_key}"
    )


def build_pending_review_queue(report: ETLReport) -> PendingReviewQueue:
    """Collect unresolved grains, speculative FKs, entity matches, and ambiguous columns/currencies."""
    items: list[PendingReviewItem] = []
    sem = report.semantic_understanding
    graph = report.relationship_graph

    if sem is not None:
        for t in sem.tables:
            fp = compute_sheet_schema_fingerprint([c.column_name for c in t.columns])
            if t.inference.unresolved or len(t.alternative_grains) > 0:
                opts = [",".join(t.primary_grain.key_columns)] if t.primary_grain.key_columns else []
                opts.extend(",".join(alt.key_columns) for alt in t.alternative_grains if alt.key_columns)
                items.append(
                    PendingReviewItem(
                        item_id=_item_id("grain", t.sheet_id),
                        kind=ReviewItemKind.UNRESOLVED_GRAIN,
                        target=t.sheet_name,
                        summary=(
                            f"Table '{t.sheet_name}' has unresolved or competing grain "
                            f"('{t.primary_grain.grain_description}')."
                        ),
                        options=list(dict.fromkeys(opts)),
                        evidence=t.primary_grain.supporting_evidence + t.primary_grain.contradicting_evidence,
                        confidence=t.primary_grain.confidence,
                        metadata={
                            "sheet_id": t.sheet_id,
                            "sheet_name": t.sheet_name,
                            "schema_fingerprint": fp,
                            "valid_columns": [c.column_name for c in t.columns],
                        },
                    )
                )
            for c in t.columns:
                if c.is_ambiguous or c.inference.unresolved:
                    items.append(
                        PendingReviewItem(
                            item_id=_item_id("col", t.sheet_id, c.column_name),
                            kind=ReviewItemKind.AMBIGUOUS_COLUMN,
                            target=f"{t.sheet_name}.{c.column_name}",
                            summary=(
                                f"Column '{t.sheet_name}.{c.column_name}' is ambiguous "
                                f"(role={c.business_role.value}, conf={c.inference.calibrated_confidence})."
                            ),
                            options=[c.business_role.value, *c.inference.alternative_interpretations],
                            evidence=c.inference.supporting_evidence + c.inference.contradicting_evidence,
                            confidence=c.inference.calibrated_confidence,
                            metadata={
                                "sheet_id": t.sheet_id,
                                "sheet_name": t.sheet_name,
                                "column_name": c.column_name,
                                "current_role": c.business_role.value,
                            },
                        )
                    )

    if graph is not None:
        node_names = {n.sheet_id: n.sheet_name for n in graph.nodes}
        for e in graph.edges:
            if e.validation_status == ValidationStatusGraph.SPECULATIVE:
                src_n = node_names.get(e.source_sheet, e.source_sheet)
                tgt_n = node_names.get(e.target_sheet, e.target_sheet)
                sig = f"{src_n}.{','.join(e.source_columns)}->{tgt_n}.{','.join(e.target_columns)}"
                items.append(
                    PendingReviewItem(
                        item_id=_item_id("fk", e.edge_id),
                        kind=ReviewItemKind.SPECULATIVE_FK,
                        target=sig,
                        summary=f"Speculative FK edge: {sig} ({e.cardinality.value}).",
                        options=["approve", "reject"],
                        evidence=e.evidence,
                        confidence=e.confidence,
                        metadata={"edge_id": e.edge_id, "signature": sig},
                    )
                )
        for m in graph.entity_matches:
            if m.requires_human_review and not m.auto_merged:
                pk = entity_pair_key(report.dataset_slug, m)
                items.append(
                    PendingReviewItem(
                        item_id=_item_id("ent", pk),
                        kind=ReviewItemKind.ENTITY_MATCH,
                        target=f"{m.source_display_label} <-> {m.target_display_label}",
                        summary=(
                            f"Entity resolution candidate ({m.match_kind}): "
                            f"'{m.source_display_label}' vs '{m.target_display_label}'."
                        ),
                        options=["approve", "reject"],
                        evidence=m.matching_signals + m.conflicting_attributes,
                        confidence=m.confidence,
                        metadata={
                            "pair_key": pk,
                            "entity_domain": m.entity_domain,
                            "source_sheet": m.source_sheet,
                            "source_record_key": m.source_record_key,
                            "source_label": m.source_display_label,
                            "target_sheet": m.target_sheet,
                            "target_record_key": m.target_record_key,
                            "target_label": m.target_display_label,
                        },
                    )
                )

    if any("Rs" in w or "ambiguous currency" in w.lower() for w in report.warnings):
        # Find currency-like columns if semantic context exists
        curr_sheet, curr_col = None, None
        if sem is not None:
            for t in sem.tables:
                for c in t.columns:
                    if c.semantic_type == "currency_code" or any(tok in c.column_name for tok in ("curr", "currency")):
                        curr_sheet, curr_col = t.sheet_name, c.column_name
                        break
        items.append(
            PendingReviewItem(
                item_id=_item_id("curr", report.dataset_slug, curr_sheet or "", curr_col or "", "Rs"),
                kind=ReviewItemKind.CURRENCY_ALIAS,
                target=f"{curr_sheet}.{curr_col}:Rs" if curr_sheet and curr_col else "Rs",
                summary="Ambiguous currency symbol 'Rs' detected; confirm canonical ISO-4217 code.",
                options=["INR", "PKR", "LKR", "NPR"],
                evidence=["Detected 'Rs' in currency column"],
                confidence=0.5,
                metadata={"alias": "Rs", "sheet_name": curr_sheet, "column_name": curr_col},
            )
        )

    return PendingReviewQueue(
        job_id=report.job_id,
        dataset_slug=report.dataset_slug,
        pending_count=len(items),
        items=items,
    )


class SemanticMemoryStore:
    """Tenant- and dataset-scoped semantic memory backed by SQL + JSON with explicit persistence status."""

    def __init__(self) -> None:
        self._cache: dict[str, SemanticMemorySnapshot] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _mem_key(workspace_id: str, dataset_slug: str) -> str:
        safe_ws = workspace_id.strip() or "default"
        return f"{safe_ws}:{dataset_slug}"

    def _get_lock(self, mem_key: str) -> asyncio.Lock:
        if mem_key not in self._locks:
            self._locks[mem_key] = asyncio.Lock()
        return self._locks[mem_key]

    def _disk_path(self, workspace_id: str, dataset_slug: str) -> Path:
        safe_ws = workspace_id.strip() or "default"
        return Path("data/semantic_memory") / safe_ws / f"{dataset_slug}.json"

    async def load(
        self,
        dataset_slug: str,
        *,
        workspace_id: str = "default",
        engine: AsyncEngine | None = None,
        bypass_cache: bool = False,
    ) -> SemanticMemorySnapshot:
        mkey = self._mem_key(workspace_id, dataset_slug)
        async with self._get_lock(mkey):
            if not bypass_cache and mkey in self._cache:
                return self._cache[mkey]

            target = engine or app_engine
            try:
                async with target.connect() as conn:
                    row = (
                        await conn.execute(
                            text("SELECT memory_json FROM datapilot_semantic_memory WHERE memory_key = :mkey"),
                            {"mkey": mkey},
                        )
                    ).first()
                if row is not None:
                    snap = SemanticMemorySnapshot.model_validate_json(row[0])
                    self._cache[mkey] = snap
                    return snap
            except Exception as exc:
                logger.debug("semantic_memory_db_load_skipped", memory_key=mkey, error=str(exc))

            disk = self._disk_path(workspace_id, dataset_slug)
            if disk.exists():
                snap = SemanticMemorySnapshot.model_validate_json(disk.read_text(encoding="utf-8"))
                self._cache[mkey] = snap
                return snap

            snap = SemanticMemorySnapshot(workspace_id=workspace_id, dataset_slug=dataset_slug)
            self._cache[mkey] = snap
            return snap

    async def save(
        self,
        snap: SemanticMemorySnapshot,
        *,
        engine: AsyncEngine | None = None,
    ) -> PersistenceStatus:
        mkey = self._mem_key(snap.workspace_id, snap.dataset_slug)
        async with self._get_lock(mkey):
            snap.updated_at = datetime.now(timezone.utc)
            self._cache[mkey] = snap
            status = PersistenceStatus()

            try:
                disk = self._disk_path(snap.workspace_id, snap.dataset_slug)
                disk.parent.mkdir(parents=True, exist_ok=True)
                disk.write_text(snap.model_dump_json(indent=2), encoding="utf-8")
                status.persisted_to_disk = True
            except Exception as exc:
                logger.warning("semantic_memory_disk_save_failed", memory_key=mkey, error=str(exc))

            target = engine or app_engine
            try:
                async with target.begin() as conn:
                    await conn.execute(
                        text(
                            """
                            CREATE TABLE IF NOT EXISTS datapilot_semantic_memory (
                                memory_key TEXT PRIMARY KEY,
                                workspace_id TEXT NOT NULL,
                                dataset_slug TEXT NOT NULL,
                                updated_at TEXT NOT NULL,
                                memory_json TEXT NOT NULL
                            )
                            """
                        )
                    )
                    existing = (
                        await conn.execute(
                            text("SELECT memory_key FROM datapilot_semantic_memory WHERE memory_key = :mkey"),
                            {"mkey": mkey},
                        )
                    ).first()
                    payload = {
                        "mkey": mkey,
                        "ws": snap.workspace_id,
                        "slug": snap.dataset_slug,
                        "updated_at": snap.updated_at.isoformat(),
                        "memory_json": snap.model_dump_json(),
                    }
                    if existing is None:
                        await conn.execute(
                            text(
                                "INSERT INTO datapilot_semantic_memory "
                                "(memory_key, workspace_id, dataset_slug, updated_at, memory_json) "
                                "VALUES (:mkey, :ws, :slug, :updated_at, :memory_json)"
                            ),
                            payload,
                        )
                    else:
                        await conn.execute(
                            text(
                                "UPDATE datapilot_semantic_memory "
                                "SET updated_at = :updated_at, memory_json = :memory_json "
                                "WHERE memory_key = :mkey"
                            ),
                            payload,
                        )
                    status.persisted_to_db = True
            except Exception as exc:
                logger.warning("semantic_memory_db_save_failed", memory_key=mkey, error=str(exc))

            if not status.persisted_to_db and not status.persisted_to_disk:
                raise RuntimeError(f"Failed to persist SemanticMemory '{mkey}' to both DB and disk.")
            return status


semantic_memory_store = SemanticMemoryStore()


def apply_semantic_memory(
    memory: SemanticMemorySnapshot,
    semantic: BatchSemanticUnderstanding | None,
    graph: CanonicalRelationshipGraph | None,
    *,
    evidence: BatchEvidenceProfile | None = None,
    business_rules: BatchBusinessRulesAndMetrics | None = None,
) -> None:
    """Apply confirmed workspace semantic memory onto current models ONLY after validating current data."""
    ev_by_sheet = {s.sheet_id: s for s in evidence.sheets} if evidence else {}

    if semantic is not None:
        for t in semantic.tables:
            cur_cols = [c.column_name for c in t.columns]
            cur_fp = compute_sheet_schema_fingerprint(cur_cols)

            if t.sheet_name in memory.confirmed_grains:
                entry = memory.confirmed_grains[t.sheet_name]
                cols = entry.columns
                sev = ev_by_sheet.get(t.sheet_id)
                cols_exist = bool(cols) and all(c in cur_cols for c in cols)
                fp_matches = entry.schema_fingerprint == cur_fp

                # Re-verify actual uniqueness & nullability on current upload when evidence is available
                is_valid_now = cols_exist
                if cols_exist and sev is not None:
                    col_ev = {c.column_name: c for c in sev.columns}
                    null_free = all(c in col_ev and col_ev[c].null_count == 0 for c in cols)
                    if len(cols) == 1:
                        uniq = cols[0] in sev.candidate_keys
                    else:
                        uniq = any(set(ck.columns) == set(cols) for ck in sev.composite_candidate_keys)
                    is_valid_now = null_free and uniq

                if is_valid_now:
                    t.primary_grain.key_columns = list(cols)
                    t.primary_grain.is_composite = len(cols) > 1
                    t.primary_grain.grain_description = f"one row per ({', '.join(cols)}) [human_confirmed]"
                    t.primary_grain.supporting_evidence.append(
                        f"human_confirmed_grain={cols}; schema_fp_match={fp_matches}"
                    )
                    t.primary_grain.confidence = 0.96 if fp_matches else 0.85
                    t.inference.unresolved = False
                    t.inference.safe_for_downstream = True
                else:
                    # NEVER mark invalid confirmed grain safe!
                    t.primary_grain.contradicting_evidence.append(
                        f"confirmed_grain_invalid_on_current_upload:{cols} (exists={cols_exist}, fp_match={fp_matches})"
                    )
                    t.inference.contradicting_evidence.append("confirmed_grain_invalid_on_current_upload")
                    t.inference.unresolved = True
                    t.inference.safe_for_downstream = False
                    t.inference.abstention_reason = "Previously confirmed grain failed uniqueness/nullability on current upload."

            for c in t.columns:
                k = f"{t.sheet_name}.{c.column_name}"
                if k in memory.confirmed_column_roles:
                    new_role = BusinessRole(memory.confirmed_column_roles[k])
                    if c.business_role == BusinessRole.PII and new_role != BusinessRole.PII:
                        c.inference.contradicting_evidence.append("blocked_pii_downgrade_from_memory")
                    else:
                        c.business_role = new_role
                        c.is_ambiguous = False
                        c.inference.unresolved = False
                        c.inference.safe_for_downstream = True
                        c.inference.calibrated_confidence = 0.96
                        c.inference.supporting_evidence.append("human_confirmed_role")

                # Apply column-contextual currency alias
                for alias_key, calias in memory.currency_aliases.items():
                    matches_col = (
                        (calias.sheet_name == t.sheet_name and calias.column_name == c.column_name)
                        or (calias.sheet_name is None and c.semantic_type == "currency_code")
                    )
                    if matches_col:
                        c.currency = calias.canonical_iso
                        c.inference.supporting_evidence.append(
                            f"observed_symbol:{calias.observed_symbol}->confirmed:{calias.canonical_iso}"
                        )
                        if business_rules is not None:
                            for m in business_rules.metrics:
                                if m.sheet_id == t.sheet_id and (
                                    m.column_name == c.column_name or m.currency in (None, calias.observed_symbol)
                                ):
                                    m.currency = calias.canonical_iso
                                    m.evidence.append(
                                        f"observed_symbol:{calias.observed_symbol}->confirmed:{calias.canonical_iso}"
                                    )

    if graph is not None:
        node_names = {n.sheet_id: n.sheet_name for n in graph.nodes}
        for e in graph.edges:
            src_n = node_names.get(e.source_sheet, e.source_sheet)
            tgt_n = node_names.get(e.target_sheet, e.target_sheet)
            sig = f"{src_n}.{','.join(e.source_columns)}->{tgt_n}.{','.join(e.target_columns)}"
            if sig in memory.approved_fks:
                e.validation_status = ValidationStatusGraph.VALIDATED
                e.safe_for_downstream = True
                e.confidence = 0.98
                e.evidence.append("human_confirmed_in_semantic_memory")
            elif sig in memory.rejected_fks:
                e.validation_status = ValidationStatusGraph.UNSAFE_FOR_JOIN
                e.safe_for_downstream = False
                e.evidence.append("human_rejected_in_semantic_memory")

        for m in graph.entity_matches:
            pk = entity_pair_key(memory.dataset_slug, m)
            if pk in memory.approved_entity_pairs:
                m.requires_human_review = False
                m.confidence = 0.98
                m.matching_signals.append(f"human_confirmed_pair:{pk}")
            elif pk in memory.rejected_entity_pairs:
                m.requires_human_review = False
                m.confidence = 0.05
                m.conflicting_attributes.append(f"human_rejected_pair:{pk}")


async def resolve_review_item(
    report: ETLReport,
    item_id: str,
    req: ReviewResolutionRequest,
    *,
    workspace_id: str = "default",
    engine: AsyncEngine | None = None,
) -> tuple[SemanticMemorySnapshot, PersistenceStatus]:
    """Validate and resolve one PendingReviewItem, update ETLReport, and persist to SemanticMemoryStore."""
    queue = build_pending_review_queue(report)
    item = next((i for i in queue.items if i.item_id == item_id), None)
    if item is None:
        raise KeyError(f"Unknown review item_id: {item_id}")

    allowed = _ALLOWED_ACTIONS.get(item.kind, ())
    if req.action not in allowed:
        raise ValueError(
            f"Action '{req.action.value}' is not allowed for review kind '{item.kind.value}'. "
            f"Allowed: {[a.value for a in allowed]}"
        )

    memory = await semantic_memory_store.load(
        report.dataset_slug, workspace_id=workspace_id, engine=engine
    )

    if item.kind == ReviewItemKind.SPECULATIVE_FK:
        sig = item.metadata["signature"]
        if req.action == ReviewResolutionAction.APPROVE:
            if sig not in memory.approved_fks:
                memory.approved_fks.append(sig)
            if sig in memory.rejected_fks:
                memory.rejected_fks.remove(sig)
        elif req.action == ReviewResolutionAction.REJECT:
            if sig not in memory.rejected_fks:
                memory.rejected_fks.append(sig)
            if sig in memory.approved_fks:
                memory.approved_fks.remove(sig)

    elif item.kind == ReviewItemKind.ENTITY_MATCH:
        pk = item.metadata["pair_key"]
        entry = EntityDecisionEntry(
            pair_key=pk,
            entity_domain=item.metadata["entity_domain"],
            source_sheet=item.metadata["source_sheet"],
            source_record_key=item.metadata["source_record_key"],
            source_label=item.metadata["source_label"],
            target_sheet=item.metadata["target_sheet"],
            target_record_key=item.metadata["target_record_key"],
            target_label=item.metadata["target_label"],
            canonical_label=req.chosen_value or item.metadata["target_label"],
        )
        if req.action == ReviewResolutionAction.APPROVE:
            memory.approved_entity_pairs[pk] = entry
            memory.rejected_entity_pairs.pop(pk, None)
        elif req.action == ReviewResolutionAction.REJECT:
            memory.rejected_entity_pairs[pk] = entry
            memory.approved_entity_pairs.pop(pk, None)

    elif item.kind == ReviewItemKind.CURRENCY_ALIAS:
        if not req.chosen_value or req.chosen_value.strip().upper() not in _ISO_4217_REF:
            raise ValueError(
                f"Invalid ISO-4217 currency code '{req.chosen_value}'. "
                f"Must be one of {sorted(_ISO_4217_REF)}."
            )
        iso = req.chosen_value.strip().upper()
        alias_sym = item.metadata["alias"]
        c_entry = CurrencyAliasEntry(
            observed_symbol=alias_sym,
            canonical_iso=iso,
            sheet_name=item.metadata.get("sheet_name"),
            column_name=item.metadata.get("column_name"),
        )
        akey = f"{c_entry.sheet_name or '*'}.{c_entry.column_name or '*'}:{alias_sym}"
        memory.currency_aliases[akey] = c_entry

    elif item.kind == ReviewItemKind.UNRESOLVED_GRAIN:
        if not req.chosen_value:
            raise ValueError("chosen_value (comma-separated key columns) is required for UNRESOLVED_GRAIN.")
        cols = [c.strip() for c in req.chosen_value.split(",") if c.strip()]
        valid_cols = set(item.metadata.get("valid_columns", []))
        if not cols or any(c not in valid_cols for c in cols):
            raise ValueError(f"Chosen grain columns {cols} do not all exist in table columns {sorted(valid_cols)}.")
        # Require chosen grain to match a discovered unique candidate key option
        if not item.options or ",".join(cols) not in item.options:
            raise ValueError(
                f"Chosen grain {cols} is not among verified candidate key options {item.options}."
            )
        memory.confirmed_grains[item.metadata["sheet_name"]] = ConfirmedGrainEntry(
            columns=cols,
            schema_fingerprint=item.metadata["schema_fingerprint"],
        )

    elif item.kind == ReviewItemKind.AMBIGUOUS_COLUMN:
        if not req.chosen_value:
            raise ValueError("chosen_value (BusinessRole) is required for AMBIGUOUS_COLUMN.")
        try:
            role = BusinessRole(req.chosen_value.strip().lower())
        except ValueError as exc:
            raise ValueError(f"Invalid BusinessRole '{req.chosen_value}'.") from exc
        if item.metadata.get("current_role") == BusinessRole.PII.value and role != BusinessRole.PII:
            raise ValueError("Cannot downgrade a PII column to a non-PII BusinessRole.")
        key = f"{item.metadata['sheet_name']}.{item.metadata['column_name']}"
        memory.confirmed_column_roles[key] = role.value

    apply_semantic_memory(
        memory,
        report.semantic_understanding,
        report.relationship_graph,
        business_rules=report.business_rules_and_metrics,
    )
    persisted = await semantic_memory_store.save(memory, engine=engine)
    return memory, persisted
