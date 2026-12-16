from __future__ import annotations

from dataclasses import dataclass

import polars as pl

from app.schemas.ingestion import SchemaBlueprint, TableRole, TargetTableSpec


@dataclass
class PreparedTable:
    """Materialized, ordered, and validated table ready for database loading."""

    spec: TargetTableSpec
    dataframe: pl.DataFrame
    quarantined_rows: int = 0


def _topological_sort_tables(tables: list[TargetTableSpec]) -> list[TargetTableSpec]:
    """Order tables so referenced Dimension tables load before Fact/Bridge tables."""
    table_map = {t.table_name: t for t in tables}
    visited: set[str] = set()
    ordered: list[TargetTableSpec] = []

    def visit(name: str, stack: set[str]) -> None:
        if name in visited or name not in table_map or name in stack:
            return
        stack.add(name)
        for fk in table_map[name].foreign_keys:
            visit(fk.references_table, stack)
        stack.remove(name)
        visited.add(name)
        ordered.append(table_map[name])

    # Process dimensions first, then others
    for t in sorted(tables, key=lambda x: 0 if x.role == TableRole.DIMENSION else 1):
        visit(t.table_name, set())

    return ordered


def _union_source_sheets(
    source_sheet_ids: list[str],
    dataframes: dict[str, pl.DataFrame],
) -> pl.DataFrame:
    frames = [dataframes[sid] for sid in source_sheet_ids if sid in dataframes]
    if not frames:
        return pl.DataFrame()
    if len(frames) == 1:
        return frames[0]
    return pl.concat(frames, how="diagonal_relaxed")


def prepare_tables(
    blueprint: SchemaBlueprint,
    dataframes: dict[str, pl.DataFrame],
) -> list[PreparedTable]:
    """Transform cleaned sheet DataFrames into normalized, load-ready PreparedTables."""
    ordered_specs = _topological_sort_tables(blueprint.tables)
    prepared: list[PreparedTable] = []
    loaded_keys: dict[tuple[str, str], set] = {}

    for spec in ordered_specs:
        if spec.role == TableRole.IGNORE:
            continue

        raw_df = _union_source_sheets(spec.source_sheet_ids, dataframes)
        if raw_df.is_empty():
            continue

        # Map source columns -> target columns
        select_exprs: list[pl.Expr] = []
        target_col_names: list[str] = []
        for col_spec in spec.columns:
            if col_spec.name == "id" and spec.use_surrogate_key and col_spec.source_column is None:
                continue
            src = col_spec.source_column or col_spec.name
            if src in raw_df.columns:
                select_exprs.append(pl.col(src).alias(col_spec.name))
                target_col_names.append(col_spec.name)

        if not select_exprs:
            continue

        df = raw_df.select(select_exprs)

        # If this is an extracted dimension, deduplicate on natural key or all columns
        if spec.extract_from_sheet_id or spec.role == TableRole.DIMENSION:
            dedup_cols = [
                pk for pk in spec.primary_key if pk in df.columns and pk != "id"
            ] or target_col_names
            df = df.unique(subset=dedup_cols, maintain_order=True)

        # Quarantine rows with nulls in non-nullable PK or non-nullable FK columns
        required_cols = [
            c.name
            for c in spec.columns
            if (not c.nullable or c.is_primary_key)
            and c.name in df.columns
            and not (c.name == "id" and spec.use_surrogate_key)
        ]

        quarantined = 0
        if required_cols:
            valid_mask = pl.all_horizontal([pl.col(c).is_not_null() for c in required_cols])
            valid_df = df.filter(valid_mask)
            quarantined += df.height - valid_df.height
            df = valid_df

        # Enforce referential integrity: quarantine child rows with orphan FKs
        for fk in spec.foreign_keys:
            valid_targets = loaded_keys.get((fk.references_table, fk.references_column))
            if valid_targets is not None and fk.column in df.columns:
                before_fk = df.height
                df = df.filter(
                    pl.col(fk.column).is_null() | pl.col(fk.column).is_in(list(valid_targets))
                )
                quarantined += before_fk - df.height

        # Record valid key values for downstream FK checks
        for pk_col in spec.primary_key:
            if pk_col in df.columns:
                loaded_keys[(spec.table_name, pk_col)] = set(df[pk_col].drop_nulls().to_list())

        prepared.append(
            PreparedTable(
                spec=spec,
                dataframe=df,
                quarantined_rows=quarantined,
            )
        )

    return prepared
