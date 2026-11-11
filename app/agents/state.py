from typing import TypedDict, Any


class AgentState(TypedDict):

    # User input
    question: str

    # Database context
    schema_context: str
    intent: dict | None

    # SQL generation
    sql_query: str
    sql_reasoning: str

    # Execution
    query_result: dict[str, Any] | None

    # Error handling
    error: str | None
    attempts: int

    # Final response
    final_answer: str