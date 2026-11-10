def build_schema_context(schema: dict) -> str:

    context = []

    for table_name, metadata in schema.items():

        context.append(
            f"\nTABLE: {table_name}"
        )

        context.append("COLUMNS:")

        for column in metadata["columns"]:

            context.append(
                f"- {column['name']} "
                f"({column['type']})"
            )

        context.append(
            f"PRIMARY KEYS: {metadata['primary_keys']}"
        )

        context.append("FOREIGN KEYS:")

        for fk in metadata["foreign_keys"]:

            source = fk["constrained_columns"]

            target_table = fk["referred_table"]

            target = fk["referred_columns"]

            context.append(
                f"- {source} -> "
                f"{target_table}.{target}"
            )

    return "\n".join(context)