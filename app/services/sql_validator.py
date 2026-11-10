import sqlglot

from sqlglot import exp


class SQLValidationError(Exception):
    pass


MAX_ROWS = 1000


def validate_sql(query: str) -> str:

    if not query or not query.strip():
        raise SQLValidationError("Empty SQL query")

    try:

        statements = sqlglot.parse(
            query,
            read="postgres"
        )

    except sqlglot.errors.ParseError as error:

        raise SQLValidationError(
            f"Invalid SQL syntax: {error}"
        )

    # Reject multiple SQL statements
    if len(statements) != 1:
        raise SQLValidationError(
            "Only one SQL statement is allowed"
        )

    expression = statements[0]

    # Only allow SELECT statements
    if not isinstance(expression, exp.Select):

        raise SQLValidationError(
            "Only SELECT queries are permitted"
        )

    BLOCKED_FUNCTIONS = {
    "pg_sleep",
    "pg_read_file",
    "pg_read_binary_file",
    "pg_ls_dir",
    "lo_import",
    "lo_export",
    "dblink",
    "set_config",
    "pg_terminate_backend",
    "pg_cancel_backend"
}

    for function in expression.find_all(exp.Anonymous):

        if function.name.lower() in BLOCKED_FUNCTIONS:

            raise SQLValidationError(
                f"Function not permitted: {function.name}"
        )
    FORBIDDEN_NODES = {
        "insert",
        "update",
        "delete",
        "create",
        "drop",
        "alter",
        "merge",
        "command",
        "copy",
        "grant",
        "revoke"
    }

    for node in expression.walk():

        if node.key in FORBIDDEN_NODES:

            raise SQLValidationError(
                f"Forbidden SQL operation: {node.key}"
            )
    # Reject SELECT INTO
    if expression.args.get("into") is not None:

        raise SQLValidationError(
            "SELECT INTO is not permitted"
        )

    # Reject row-locking queries
    if expression.args.get("locks"):

        raise SQLValidationError(
            "Row locking is not permitted"
        )

    # Enforce maximum outer result size
    existing_limit = expression.args.get("limit")

    if existing_limit is None:

        expression.set(
            "limit",
            exp.Limit(
                expression=exp.Literal.number(MAX_ROWS)
            )
        )

    else:

        limit_value = existing_limit.expression

        if (
            not isinstance(limit_value, exp.Literal)
            or not limit_value.is_number
        ):
            raise SQLValidationError(
                "LIMIT must be a numeric literal"
            )

        if int(limit_value.this) > MAX_ROWS:

            existing_limit.set(
                "expression",
                exp.Literal.number(MAX_ROWS)
            )

    return expression.sql(dialect="postgres")