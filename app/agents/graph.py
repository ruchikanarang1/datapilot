from langgraph.graph import StateGraph, START, END

from app.agents.state import AgentState

from app.agents.nodes import (
    schema_node,
    extract_intent_node,
    verify_sql_node,
    generate_sql_node,
    validate_sql_node,
    execute_sql_node,
    answer_node
)


MAX_ATTEMPTS = 3


async def failure_node(state):

    return {
        "final_answer": (
            "I couldn't safely complete this query "
            "after multiple attempts. Please rephrase "
            "your question or contact an administrator."
        )
    }
def route_after_semantic_verification(state):

    if not state.get("error"):
        return "validate"

    if state["attempts"] >= MAX_ATTEMPTS:
        return "stop"

    return "retry"

def route_after_validation(state):

    if state.get("error"):

        if state["attempts"] >= MAX_ATTEMPTS:
            return "stop"

        return "retry"

    return "execute"


def route_after_execution(state):

    if state.get("error"):

        if state["attempts"] >= MAX_ATTEMPTS:
            return "stop"

        return "retry"

    return "answer"


def build_graph():

    workflow = StateGraph(AgentState)

    # Register nodes
    workflow.add_node("schema", schema_node)

    workflow.add_node("extract_intent", extract_intent_node)

    workflow.add_node("generate_sql", generate_sql_node)

    workflow.add_node("verify_sql", verify_sql_node)

    workflow.add_node("validate_sql", validate_sql_node)

    workflow.add_node("execute_sql", execute_sql_node)

    workflow.add_node("answer", answer_node)

    workflow.add_node("failure", failure_node)

    workflow.add_edge(START, "schema")
    workflow.add_edge("schema", "extract_intent")
    workflow.add_edge("extract_intent", "generate_sql")
    workflow.add_edge("generate_sql", "verify_sql")

    workflow.add_conditional_edges(
        "verify_sql",
        route_after_semantic_verification,
        {
            "validate": "validate_sql",
            "retry": "generate_sql",
            "stop": "failure"
        }
)

    # Validation routing
    workflow.add_conditional_edges(
        "validate_sql",
        route_after_validation,
        {
            "execute": "execute_sql",
            "retry": "generate_sql",
            "stop": "failure"
        }
    )

    # Execution routing
    workflow.add_conditional_edges(
        "execute_sql",
        route_after_execution,
        {
            "answer": "answer",
            "retry": "generate_sql",
            "stop": "failure"
        }
    )

    # Finish
    workflow.add_edge("answer", END)

    workflow.add_edge("failure", END)

    return workflow.compile()


agent = build_graph()