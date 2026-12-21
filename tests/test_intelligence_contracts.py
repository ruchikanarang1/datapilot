from __future__ import annotations

from app.schemas.cleaning_plan import ContradictionSeverity
from app.schemas.ingestion import ForeignKeySpec, SchemaBlueprint, TableRole, TargetColumnSpec, TargetTableSpec
from app.schemas.intelligence_context import DecisionOrigin
from app.schemas.relationship_graph import (
    CanonicalRelationshipGraph,
    GraphRelationshipEdge,
    GraphTableNode,
    RelationshipCardinality,
    RelationshipType,
    ResolvedKeySpec,
    ValidationStatusGraph,
)
from app.schemas.semantic_understanding import (
    BatchSemanticUnderstanding,
    GrainHypothesis,
    TableKind,
    TableSemanticUnderstanding,
)
from app.services.ingestion.intelligence_gates import (
    build_shared_intelligence_context,
    enforce_upstream_intelligence,
    validate_blueprint_before_load,
)


def test_shared_intelligence_context_gates_and_origins():
    sem = BatchSemanticUnderstanding(
        engine_mode="hybrid_llm_evidence",
        tables=[
            TableSemanticUnderstanding(
                sheet_id="s1",
                sheet_name="ledger",
                business_purpose="Customer and vendor master",
                business_domain="accounting",
                row_representation="one row per ledger",
                table_kind=TableKind.MASTER_REFERENCE,
                primary_grain=GrainHypothesis(
                    key_columns=["name"],
                    grain_description="one row per ledger",
                    confidence=0.92,
                    supporting_evidence=["human_confirmed_grain=['name']"],
                ),
                columns=[],
                inference={
                    "proposed_interpretation": "master_reference",
                    "calibrated_confidence": 0.92,
                    "unresolved": False,
                    "safe_for_downstream": True,
                    "supporting_evidence": ["human_confirmed_grain"],
                },
            ),
            TableSemanticUnderstanding(
                sheet_id="s2",
                sheet_name="mystery_sheet",
                business_purpose="Unknown",
                business_domain="unknown",
                row_representation="unknown",
                table_kind=TableKind.TRANSACTIONAL,
                primary_grain=GrainHypothesis(key_columns=[], grain_description="unresolved", confidence=0.2),
                columns=[],
                inference={
                    "proposed_interpretation": "unknown",
                    "calibrated_confidence": 0.2,
                    "unresolved": True,
                    "safe_for_downstream": False,
                    "abstention_reason": "No unique key",
                },
            ),
        ],
    )
    graph = CanonicalRelationshipGraph(
        nodes=[
            GraphTableNode(
                sheet_id="s1",
                sheet_name="ledger",
                business_domain="accounting",
                business_purpose="master",
                table_kind="master_reference",
                grain_description="one row per ledger",
                resolved_key=ResolvedKeySpec(sheet_id="s1", sheet_name="ledger", key_columns=["name"], confidence=0.92),
            )
        ],
        edges=[
            GraphRelationshipEdge(
                edge_id="e_safe",
                source_sheet="s2",
                source_columns=["ledgername"],
                target_sheet="s1",
                target_columns=["name"],
                relationship_type=RelationshipType.FOREIGN_KEY,
                cardinality=RelationshipCardinality.MANY_TO_ONE,
                confidence=0.95,
                validation_status=ValidationStatusGraph.VALIDATED,
                safe_for_downstream=True,
            ),
            GraphRelationshipEdge(
                edge_id="e_spec",
                source_sheet="s1",
                source_columns=["name"],
                target_sheet="s2",
                target_columns=["ledgername"],
                relationship_type=RelationshipType.FOREIGN_KEY,
                cardinality=RelationshipCardinality.ONE_TO_MANY,
                confidence=0.45,
                validation_status=ValidationStatusGraph.SPECULATIVE,
                safe_for_downstream=False,
            ),
        ],
    )

    ctx = build_shared_intelligence_context(
        dataset_slug="tally_test",
        semantic=sem,
        graph=graph,
        business_rules=None,
    )
    assert ctx.schema_version == "1.0"
    assert ctx.table_kinds["ledger"] == "dimension"
    assert "ledger" in ctx.table_grains
    assert "mystery_sheet" in ctx.unvalidated_tables
    assert "mystery_sheet" not in ctx.table_grains  # unvalidated never treated as fact
    assert ctx.decision_origins["table:ledger"] == DecisionOrigin.USER_CORRECTION
    assert ctx.decision_origins["table:mystery_sheet"] == DecisionOrigin.LLM
    assert len(ctx.validated_edges) == 1
    assert ctx.validated_edges[0]["target_table"] == "ledger"
    assert ctx.gate_results[0].passed is True

    # Blueprint enforcement: ledger must become DIMENSION, not FACT, and validated FK wired
    bp = SchemaBlueprint(
        dataset_slug="tally_test",
        domain_summary="Accounting",
        reasoning="Test blueprint",
        tables=[
            TargetTableSpec(
                table_name="tbl_ledger",
                role=TableRole.FACT,
                source_sheet_ids=["s1"],
                columns=[TargetColumnSpec(name="name", sql_type="TEXT", source_column="name")],
                primary_key=["name"],
            ),
            TargetTableSpec(
                table_name="tbl_mystery_sheet",
                role=TableRole.FACT,
                source_sheet_ids=["s2"],
                columns=[TargetColumnSpec(name="ledgername", sql_type="TEXT", source_column="ledgername")],
                primary_key=["ledgername"],
            ),
        ],
    )
    enforced = enforce_upstream_intelligence(bp, ctx)
    assert enforced.tables[0].role == TableRole.DIMENSION
    assert len(enforced.tables[1].foreign_keys) == 1
    assert enforced.tables[1].foreign_keys[0].references_table == "tbl_ledger"

    gate = validate_blueprint_before_load(enforced, ctx)
    assert gate.passed is True

    # Broken FK must fail pre-load gate
    enforced.tables[1].foreign_keys.append(
        ForeignKeySpec(column="ledgername", references_table="missing_tbl", references_column="id")
    )
    bad_gate = validate_blueprint_before_load(enforced, ctx)
    assert bad_gate.passed is False
    assert bad_gate.blocked_reasons
