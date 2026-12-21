from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.engine import app_engine
from app.schemas.canonical_table import CanonicalTable, ConnectionIntelligenceBundle
from app.schemas.relationship_graph import (
    CanonicalRelationshipGraph,
    GraphRelationshipEdge,
    RelationshipCardinality,
    RelationshipType,
    ValidationStatusGraph,
)
from app.services.connections.registry import connection_registry
from app.services.ingestion.business_rule_engine import discover_business_rules_and_metrics
from app.services.ingestion.cleaner import sanitize_identifier
from app.services.ingestion.evidence_profiler import build_batch_evidence_profile
from app.services.ingestion.relationship_intelligence import build_canonical_relationship_graph
from app.services.ingestion.semantic_engine import build_batch_semantic_understanding
from app.services.ingestion.semantic_memory import apply_semantic_memory, semantic_memory_store
from app.services.schema_inspector import inspect_database

logger = structlog.get_logger(__name__)

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def _quote_ident(name: str, dialect: str) -> str:
    if dialect == "mysql":
        escaped = name.replace("`", "``")
        return f"`{escaped}`"
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


async def sample_sql_connection_tables(
    engine: AsyncEngine,
    *,
    dialect: str = "postgres",
    allowed_schemas: tuple[str, ...] | list[str] = ("public",),
    sample_limit: int = 250,
    max_tables: int = 25,
) -> list[CanonicalTable]:
    """Read-only SQL sampler converting any connected SQL database into CanonicalTables."""
    schema_meta = await inspect_database(engine=engine, allowed_schemas=list(allowed_schemas))
    tables: list[CanonicalTable] = []

    for tbl_name, info in list(schema_meta.items())[:max_tables]:
        schema_name = info.get("schema") or (allowed_schemas[0] if allowed_schemas else "public")
        cols = [c["name"] for c in info.get("columns", []) if c.get("name")]
        if not cols:
            continue

        col_list = ", ".join(_quote_ident(c, dialect) for c in cols)
        if schema_name and schema_name != "main":
            qual_table = f"{_quote_ident(schema_name, dialect)}.{_quote_ident(tbl_name, dialect)}"
        else:
            qual_table = _quote_ident(tbl_name, dialect)

        if dialect == "tsql":
            sql = f"SELECT TOP {int(sample_limit)} {col_list} FROM {qual_table}"
        else:
            sql = f"SELECT {col_list} FROM {qual_table} LIMIT {int(sample_limit)}"

        rows: list[list[Any]] = []
        try:
            async with engine.connect() as conn:
                res = await conn.execute(text(sql))
                rows = [list(r) for r in res.fetchall()]
        except Exception as exc:
            logger.warning("sql_table_sample_failed", table=tbl_name, schema=schema_name, error=str(exc))

        tables.append(
            CanonicalTable(
                sheet_id=tbl_name,
                source_file=f"sql:{schema_name}",
                sheet_name=tbl_name,
                headers=cols,
                rows=rows,
                source_type="sql",
                declared_primary_key=list(info.get("primary_keys") or []),
                declared_foreign_keys=list(info.get("foreign_keys") or []),
                row_count_estimate=len(rows),
            )
        )
    return tables


def _promote_declared_foreign_keys(
    graph: CanonicalRelationshipGraph,
    tables: list[CanonicalTable],
) -> None:
    """Boost or add validated edges for declared SQL FOREIGN KEY constraints."""
    node_by_name = {n.sheet_name: n for n in graph.nodes}
    edge_index: dict[tuple[str, tuple[str, ...], str, tuple[str, ...]], GraphRelationshipEdge] = {
        (
            e.source_sheet,
            tuple(e.source_columns),
            e.target_sheet,
            tuple(e.target_columns),
        ): e
        for e in graph.edges
    }

    for tbl in tables:
        src_node = node_by_name.get(tbl.sheet_name)
        if src_node is None:
            continue
        for fk in tbl.declared_foreign_keys:
            tgt_table = fk.get("referred_table")
            src_cols = [sanitize_identifier(c, set()) for c in (fk.get("constrained_columns") or [])]
            tgt_cols = [sanitize_identifier(c, set()) for c in (fk.get("referred_columns") or [])]
            tgt_node = node_by_name.get(tgt_table) if tgt_table else None
            if tgt_node is None or not src_cols or len(src_cols) != len(tgt_cols):
                continue

            key = (src_node.sheet_id, tuple(src_cols), tgt_node.sheet_id, tuple(tgt_cols))
            existing = edge_index.get(key)
            if existing is not None:
                existing.validation_status = ValidationStatusGraph.VALIDATED
                existing.safe_for_downstream = True
                existing.confidence = max(existing.confidence, 0.99)
                if "declared_sql_foreign_key" not in existing.evidence:
                    existing.evidence.append("declared_sql_foreign_key")
            else:
                new_edge = GraphRelationshipEdge(
                    edge_id=f"fk_sql_{src_node.sheet_id}_{tgt_node.sheet_id}_{'_'.join(src_cols)}",
                    source_sheet=src_node.sheet_id,
                    source_columns=src_cols,
                    target_sheet=tgt_node.sheet_id,
                    target_columns=tgt_cols,
                    relationship_type=RelationshipType.FOREIGN_KEY,
                    cardinality=RelationshipCardinality.MANY_TO_ONE,
                    confidence=0.99,
                    validation_status=ValidationStatusGraph.VALIDATED,
                    safe_for_downstream=True,
                    evidence=["declared_sql_foreign_key"],
                )
                graph.edges.append(new_edge)
                edge_index[key] = new_edge


class ConnectionIntelligenceStore:
    """In-memory + disk/DB persistent store for external SQL ConnectionIntelligenceBundles."""

    def __init__(self) -> None:
        self._bundles: dict[str, ConnectionIntelligenceBundle] = {}

    def get(self, connection_id: str) -> ConnectionIntelligenceBundle | None:
        return self._bundles.get(connection_id)

    def find_by_schema(self, target_schema: str) -> ConnectionIntelligenceBundle | None:
        return next(
            (b for b in self._bundles.values() if b.target_schema == target_schema),
            None,
        )

    def _disk_path(self, workspace_id: str, connection_id: str) -> Path:
        safe_ws = workspace_id.strip() or "default"
        return Path("data/connection_intelligence") / safe_ws / f"{connection_id}.json"

    async def save(
        self,
        bundle: ConnectionIntelligenceBundle,
        *,
        engine: AsyncEngine | None = None,
    ) -> None:
        self._bundles[bundle.connection_id] = bundle
        try:
            disk = self._disk_path(bundle.workspace_id, bundle.connection_id)
            disk.parent.mkdir(parents=True, exist_ok=True)
            disk.write_text(bundle.model_dump_json(indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("connection_intel_disk_save_failed", connection_id=bundle.connection_id, error=str(exc))

        target = engine or app_engine
        try:
            async with target.begin() as conn:
                await conn.execute(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS datapilot_connection_intelligence (
                            connection_id TEXT PRIMARY KEY,
                            workspace_id TEXT NOT NULL,
                            target_schema TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            bundle_json TEXT NOT NULL
                        )
                        """
                    )
                )
                existing = (
                    await conn.execute(
                        text("SELECT connection_id FROM datapilot_connection_intelligence WHERE connection_id = :cid"),
                        {"cid": bundle.connection_id},
                    )
                ).first()
                params = {
                    "cid": bundle.connection_id,
                    "ws": bundle.workspace_id,
                    "schema": bundle.target_schema,
                    "ts": bundle.sampled_at.isoformat(),
                    "bjson": bundle.model_dump_json(),
                }
                if existing is None:
                    await conn.execute(
                        text(
                            "INSERT INTO datapilot_connection_intelligence "
                            "(connection_id, workspace_id, target_schema, updated_at, bundle_json) "
                            "VALUES (:cid, :ws, :schema, :ts, :bjson)"
                        ),
                        params,
                    )
                else:
                    await conn.execute(
                        text(
                            "UPDATE datapilot_connection_intelligence "
                            "SET workspace_id = :ws, target_schema = :schema, updated_at = :ts, bundle_json = :bjson "
                            "WHERE connection_id = :cid"
                        ),
                        params,
                    )
        except Exception as exc:
            logger.debug("connection_intel_db_save_skipped", connection_id=bundle.connection_id, error=str(exc))

    async def load(
        self,
        connection_id: str,
        *,
        workspace_id: str = "default",
        engine: AsyncEngine | None = None,
    ) -> ConnectionIntelligenceBundle | None:
        if connection_id in self._bundles:
            return self._bundles[connection_id]

        target = engine or app_engine
        try:
            async with target.connect() as conn:
                row = (
                    await conn.execute(
                        text("SELECT bundle_json FROM datapilot_connection_intelligence WHERE connection_id = :cid"),
                        {"cid": connection_id},
                    )
                ).first()
            if row is not None:
                bundle = ConnectionIntelligenceBundle.model_validate_json(row[0])
                self._bundles[connection_id] = bundle
                return bundle
        except Exception as exc:
            logger.debug("connection_intel_db_load_skipped", connection_id=connection_id, error=str(exc))

        disk = self._disk_path(workspace_id, connection_id)
        if disk.exists():
            bundle = ConnectionIntelligenceBundle.model_validate_json(disk.read_text(encoding="utf-8"))
            self._bundles[connection_id] = bundle
            return bundle
        return None


connection_intelligence_store = ConnectionIntelligenceStore()


async def analyze_connection_intelligence(
    connection_id: str,
    *,
    engine_override: AsyncEngine | None = None,
    dialect_override: str | None = None,
    target_schema: str | None = None,
    workspace_id: str = "default",
    sample_limit: int = 250,
    max_tables: int = 25,
    use_llm: bool = False,
    persist_engine: AsyncEngine | None = None,
) -> ConnectionIntelligenceBundle:
    """Run Phases 2.1-2.5 read-only semantic intelligence on any external SQL connection."""
    if engine_override is not None:
        engine = engine_override
        dialect = dialect_override or ("postgres" if engine.dialect.name == "postgresql" else engine.dialect.name)
        allowed = ["main"] if dialect == "sqlite" else [target_schema or "public"]
    else:
        entry = connection_registry.get_entry(connection_id)
        engine = entry.engine
        dialect = dialect_override or connection_registry.get_sqlglot_dialect(connection_id)
        allowed = (
            [target_schema]
            if target_schema
            else (["main"] if dialect == "sqlite" else list(entry.info.allowed_schemas or ("public",)))
        )

    effective_schema = target_schema or (allowed[0] if allowed else "public")
    tables = await sample_sql_connection_tables(
        engine,
        dialect=dialect,
        allowed_schemas=allowed,
        sample_limit=sample_limit,
        max_tables=max_tables,
    )
    if not tables:
        raise ValueError(f"No sampleable tables found for connection '{connection_id}' in schema '{effective_schema}'.")

    evidence = build_batch_evidence_profile(tables)
    semantic = await build_batch_semantic_understanding(evidence, use_llm=use_llm)
    graph = build_canonical_relationship_graph(evidence, semantic, tables)
    _promote_declared_foreign_keys(graph, tables)
    rules_report = discover_business_rules_and_metrics(tables, evidence, semantic)

    mem_slug = f"conn_{connection_id}"
    memory = await semantic_memory_store.load(mem_slug, workspace_id=workspace_id, engine=persist_engine)
    apply_semantic_memory(
        memory,
        semantic,
        graph,
        evidence=evidence,
        business_rules=rules_report,
    )

    warnings = list(dict.fromkeys([*graph.double_counting_risks, *rules_report.warnings]))
    bundle = ConnectionIntelligenceBundle(
        connection_id=connection_id,
        dialect=dialect,
        target_schema=effective_schema,
        workspace_id=workspace_id,
        sampled_at=datetime.now(timezone.utc),
        sample_row_limit=sample_limit,
        tables_sampled=len(tables),
        evidence=evidence,
        semantic_understanding=semantic,
        relationship_graph=graph,
        business_rules_and_metrics=rules_report,
        warnings=warnings,
    )
    await connection_intelligence_store.save(bundle, engine=persist_engine)
    logger.info(
        "connection_intelligence_analyzed",
        connection_id=connection_id,
        dialect=dialect,
        tables=len(tables),
        edges=len(graph.edges),
        metrics=len(rules_report.metrics),
    )
    return bundle
