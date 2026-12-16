from __future__ import annotations

from collections import defaultdict, deque
from hashlib import sha256

from app.services.profiling.models import (
    DatabaseProfile,
    TableProfile,
)

from .models import (
    Cardinality,
    ColumnPair,
    GraphAnalysis,
    InferredRelationshipCandidate,
    JoinPath,
    JoinPathResult,
    Relationship,
    RelationshipDiscoveryResult,
    RelationshipSource,
    RelationshipStatus,
    TableNode,
)


def _table_id(schema: str, name: str) -> str:
    return f"{schema}.{name}"


def _stable_id(*parts: str) -> str:
    raw = "|".join(parts)
    return sha256(raw.encode("utf-8")).hexdigest()[:20]


def _column_set(columns: list[str] | None) -> frozenset[str]:
    return frozenset(columns or [])


def _unique_column_sets(table: TableProfile) -> set[frozenset[str]]:
    """Return column combinations guaranteed to be unique.

    A combination is unique only when the complete combination matches
    a PK, unique constraint, or unique index.
    """
    unique_sets: set[frozenset[str]] = set()

    if table.primary_key:
        unique_sets.add(_column_set(table.primary_key))

    primary_key_columns = [
        column.name
        for column in table.columns
        if column.primary_key
    ]
    if primary_key_columns:
        unique_sets.add(_column_set(primary_key_columns))

    for constraint in table.unique_constraints:
        if constraint:
            unique_sets.add(_column_set(constraint))

    for index in table.indexes:
        if index.unique and index.columns:
            unique_sets.add(_column_set(index.columns))

    return {columns for columns in unique_sets if columns}


def _is_unique(
    columns: list[str],
    unique_sets: set[frozenset[str]],
) -> bool:
    return _column_set(columns) in unique_sets


def _column_nullable(
    table: TableProfile,
    columns: list[str],
) -> bool | None:
    column_map = {column.name: column for column in table.columns}

    if any(name not in column_map for name in columns):
        return None

    return any(column_map[name].nullable for name in columns)


def _cardinality(
    source_unique: bool,
    target_unique: bool,
) -> tuple[Cardinality, Cardinality]:
    if not target_unique:
        return Cardinality.UNKNOWN, Cardinality.UNKNOWN

    if source_unique:
        return Cardinality.ONE_TO_ONE, Cardinality.ONE_TO_ONE

    return Cardinality.MANY_TO_ONE, Cardinality.ONE_TO_MANY


def _build_declared_relationships(
    profile: DatabaseProfile,
    table_map: dict[str, TableProfile],
) -> tuple[list[Relationship], list[str]]:
    relationships: list[Relationship] = []
    warnings: list[str] = []

    unique_sets = {
        table_id: _unique_column_sets(table)
        for table_id, table in table_map.items()
    }

    for source_id, source_table in table_map.items():
        for foreign_key in source_table.foreign_keys:
            target_schema = (
                foreign_key.referred_schema or source_table.schema_name
            )
            target_id = _table_id(
                target_schema,
                foreign_key.referred_table,
            )

            source_columns = list(foreign_key.constrained_columns or [])
            target_columns = list(foreign_key.referred_columns or [])

            if not source_columns or not target_columns:
                warnings.append(
                    f"Skipped incomplete foreign key on {source_id}."
                )
                continue

            if len(source_columns) != len(target_columns):
                warnings.append(
                    f"Skipped mismatched composite foreign key on {source_id}."
                )
                continue

            target_table = table_map.get(target_id)

            if target_table is None:
                warnings.append(
                    f"Foreign key {source_id} -> {target_id} references "
                    "a table outside the profiled table set."
                )
                target_unique = False
                source_unique = _is_unique(
                    source_columns,
                    unique_sets[source_id],
                )
                nullable = _column_nullable(source_table, source_columns)
                cardinality = (
                    Cardinality.UNKNOWN,
                    Cardinality.UNKNOWN,
                )
            else:
                target_unique = _is_unique(
                    target_columns,
                    unique_sets[target_id],
                )
                source_unique = _is_unique(
                    source_columns,
                    unique_sets[source_id],
                )
                nullable = _column_nullable(source_table, source_columns)

                cardinality = _cardinality(
                    source_unique,
                    target_unique,
                )

                if not target_unique:
                    warnings.append(
                        f"Referenced columns {target_id}."
                        f"{target_columns} were not confirmed unique. "
                        "Cardinality is unknown."
                    )

            pairs = [
                ColumnPair(
                    source_column=source_column,
                    target_column=target_column,
                )
                for source_column, target_column in zip(
                    source_columns,
                    target_columns,
                    strict=True,
                )
            ]

            relationship_id = _stable_id(
                source_id,
                target_id,
                ",".join(source_columns),
                ",".join(target_columns),
            )

            evidence = [
                "Database metadata declares a foreign key.",
                "Column pairs are taken from the declared constraint.",
            ]

            if source_unique:
                evidence.append(
                    "Source foreign-key columns have a unique key."
                )

            if target_unique:
                evidence.append(
                    "Target referenced columns have a unique key."
                )

            if nullable is not None:
                evidence.append(
                    "Source-column nullability was inspected."
                )

            relationships.append(
                Relationship(
                    relationship_id=relationship_id,
                    source_table=source_id,
                    target_table=target_id,
                    column_pairs=pairs,
                    source=RelationshipSource.DECLARED_FOREIGN_KEY,
                    status=RelationshipStatus.VERIFIED,
                    cardinality=cardinality[0],
                    reverse_cardinality=cardinality[1],
                    source_columns_unique=source_unique,
                    target_columns_unique=target_unique,
                    nullable=nullable,
                    confidence=1.0,
                    evidence=evidence,
                )
            )

    return relationships, warnings


def _compatible_types(left: str, right: str) -> bool:
    """Conservative type compatibility check.

    This is a schema-level heuristic, not proof that values can be joined.
    """
    left_type = left.lower().split("(")[0].strip()
    right_type = right.lower().split("(")[0].strip()

    numeric = {
        "smallint", "integer", "bigint", "int2", "int4", "int8",
        "numeric", "decimal", "real", "double precision",
    }
    textual = {
        "character varying", "varchar", "character", "char", "text",
    }
    temporal = {
        "date", "timestamp", "timestamp without time zone",
        "timestamp with time zone",
    }

    if left_type == right_type:
        return True

    if left_type in numeric and right_type in numeric:
        return True

    if left_type in textual and right_type in textual:
        return True

    if left_type in temporal and right_type in temporal:
        return True

    return False


def _build_inferred_candidates(
    table_map: dict[str, TableProfile],
    declared_relationships: list[Relationship],
) -> list[InferredRelationshipCandidate]:
    """Find conservative schema-name candidates.

    These candidates are NOT verified joins. No data-value overlap is
    tested here, so they must never be used automatically for SQL joins.
    """
    declared_pairs = {
        (
            relationship.source_table,
            relationship.target_table,
            tuple(
                (pair.source_column, pair.target_column)
                for pair in relationship.column_pairs
            ),
        )
        for relationship in declared_relationships
    }

    unique_sets = {
        table_id: _unique_column_sets(table)
        for table_id, table in table_map.items()
    }

    candidates: list[InferredRelationshipCandidate] = []

    for source_id, source_table in table_map.items():
        source_fk_columns = {
            column
            for fk in source_table.foreign_keys
            for column in (fk.constrained_columns or [])
        }

        for source_column in source_table.columns:
            if source_column.name in source_fk_columns:
                continue

            for target_id, target_table in table_map.items():
                if source_id == target_id:
                    continue

                target_unique_sets = unique_sets[target_id]

                for target_column in target_table.columns:
                    # Enforce that the target column by itself is guaranteed unique
                    if not _is_unique(
                        [target_column.name],
                        target_unique_sets,
                    ):
                        continue

                    name_matches = (
                        source_column.name
                        == f"{target_table.name}_{target_column.name}"
                    ) or (
                        source_column.name == target_column.name
                        and target_column.primary_key
                    )

                    if not name_matches:
                        continue

                    if not _compatible_types(
                        source_column.data_type,
                        target_column.data_type,
                    ):
                        continue

                    pairs = [
                        ColumnPair(
                            source_column=source_column.name,
                            target_column=target_column.name,
                        )
                    ]

                    pair_signature = (
                        source_id,
                        target_id,
                        ((source_column.name, target_column.name),),
                    )

                    if pair_signature in declared_pairs:
                        continue

                    candidate_id = _stable_id(
                        source_id,
                        target_id,
                        source_column.name,
                        target_column.name,
                    )

                    candidates.append(
                        InferredRelationshipCandidate(
                            candidate_id=candidate_id,
                            source_table=source_id,
                            target_table=target_id,
                            column_pairs=pairs,
                            heuristic_score=0.65,
                            evidence=[
                                "Column name matches the target table and key.",
                                "Column data types are compatible.",
                                "Target column is individually unique.",
                            ],
                            limitations=[
                                "No value-overlap test has been performed.",
                                "Referential integrity is not established.",
                                "This candidate must not be used for automatic joins.",
                            ],
                        )
                    )

    return candidates


def _build_graph_analysis(
    nodes: list[TableNode],
    relationships: list[Relationship],
) -> GraphAnalysis:
    adjacency: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for node in nodes:
        adjacency[node.table_id]

    for relationship in relationships:
        source = relationship.source_table
        target = relationship.target_table

        adjacency[source].append((target, relationship.relationship_id))
        adjacency[target].append((source, relationship.relationship_id))

    visited: set[str] = set()
    components: list[list[str]] = []

    for node in sorted(adjacency):
        if node in visited:
            continue

        component: list[str] = []
        queue = deque([node])
        visited.add(node)

        while queue:
            current = queue.popleft()
            component.append(current)

            for neighbor, _ in adjacency[current]:
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)

        components.append(sorted(component))

    # Detect cycles in the undirected multigraph.
    parent = {node: node for node in adjacency}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    cycle_edges: list[str] = []

    for relationship in relationships:
        source_root = find(relationship.source_table)
        target_root = find(relationship.target_table)

        if source_root == target_root:
            cycle_edges.append(relationship.relationship_id)
        else:
            parent[source_root] = target_root

    disconnected = [
        component[0] for component in components if len(component) == 1
    ]

    return GraphAnalysis(
        connected_components=components,
        disconnected_tables=disconnected,
        contains_cycles=bool(cycle_edges),
        cycle_edges=cycle_edges,
    )


def discover_relationships(
    profile: DatabaseProfile,
) -> RelationshipDiscoveryResult:
    table_map = {
        _table_id(table.schema_name, table.name): table
        for table in profile.tables
    }

    nodes = [
        TableNode(
            table_id=table_id,
            schema_name=table.schema_name,
            table_name=table.name,
        )
        for table_id, table in sorted(table_map.items())
    ]

    relationships, warnings = _build_declared_relationships(
        profile,
        table_map,
    )

    # Include external targets as graph nodes so the graph does not
    # silently lose declared foreign-key edges.
    known_nodes = {node.table_id for node in nodes}

    for relationship in relationships:
        if relationship.target_table not in known_nodes:
            schema_name, table_name = relationship.target_table.split(
                ".", maxsplit=1
            )
            nodes.append(
                TableNode(
                    table_id=relationship.target_table,
                    schema_name=schema_name,
                    table_name=table_name,
                    is_external=True,
                )
            )
            known_nodes.add(relationship.target_table)

    inferred_candidates = _build_inferred_candidates(
        table_map,
        relationships,
    )

    graph = _build_graph_analysis(nodes, relationships)

    return RelationshipDiscoveryResult(
        profile_id=str(profile.profile_id),
        nodes=nodes,
        relationships=relationships,
        inferred_candidates=inferred_candidates,
        graph=graph,
        warnings=warnings,
    )


def find_shortest_join_paths(
    result: RelationshipDiscoveryResult,
    source_table: str,
    target_table: str,
    *,
    max_paths: int = 20,
) -> JoinPathResult:
    if max_paths < 1:
        raise ValueError("max_paths must be at least 1.")

    node_ids = {node.table_id for node in result.nodes}

    if source_table not in node_ids:
        raise ValueError(f"Unknown source table: {source_table}")

    if target_table not in node_ids:
        raise ValueError(f"Unknown target table: {target_table}")

    if source_table == target_table:
        return JoinPathResult(
            source_table=source_table,
            target_table=target_table,
            shortest_paths=[
                JoinPath(
                    source_table=source_table,
                    target_table=target_table,
                    relationship_ids=[],
                    tables=[source_table],
                    hop_count=0,
                )
            ],
        )

    adjacency: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for relationship in result.relationships:
        adjacency[relationship.source_table].append(
            (relationship.target_table, relationship.relationship_id)
        )
        adjacency[relationship.target_table].append(
            (relationship.source_table, relationship.relationship_id)
        )

    distances = {source_table: 0}
    parents: dict[str, list[tuple[str, str]]] = defaultdict(list)
    queue = deque([source_table])

    while queue:
        current = queue.popleft()

        if current == target_table:
            continue

        for neighbor, relationship_id in adjacency[current]:
            next_distance = distances[current] + 1

            if neighbor not in distances:
                distances[neighbor] = next_distance
                parents[neighbor].append((current, relationship_id))
                queue.append(neighbor)
            elif distances[neighbor] == next_distance:
                parents[neighbor].append((current, relationship_id))

    if target_table not in distances:
        return JoinPathResult(
            source_table=source_table,
            target_table=target_table,
        )

    paths: list[JoinPath] = []
    enumeration_limit = max_paths + 1

    def reconstruct(
        current: str,
        reverse_tables: list[str],
        reverse_edges: list[str],
    ) -> None:
        if len(paths) >= enumeration_limit:
            return

        if current == source_table:
            paths.append(
                JoinPath(
                    source_table=source_table,
                    target_table=target_table,
                    tables=list(reversed(reverse_tables)),
                    relationship_ids=list(reversed(reverse_edges)),
                    hop_count=len(reverse_edges),
                )
            )
            return

        for previous, relationship_id in parents[current]:
            reconstruct(
                previous,
                reverse_tables + [previous],
                reverse_edges + [relationship_id],
            )
            if len(paths) >= enumeration_limit:
                return

    reconstruct(
        target_table,
        [target_table],
        [],
    )

    truncated = len(paths) > max_paths
    paths = paths[:max_paths]

    return JoinPathResult(
        source_table=source_table,
        target_table=target_table,
        shortest_paths=paths,
        ambiguous=len(paths) > 1 or truncated,
        truncated=truncated,
    )