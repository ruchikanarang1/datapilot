from app.services.schema_inspector import inspect_database
from app.services.schema_context import build_schema_context
from app.services.semantic_validator import (
    validate_sql_semantics,
    SemanticValidationError,
)

from app.agents.state import AgentState
async def schema_node(state):

    schema = await inspect_database()

    schema_context = build_schema_context(schema)
    try:
        from app.services.connections.intelligence import connection_intelligence_store
        from app.services.ingestion.pipeline import job_store
        from app.services.ingestion.relationship_intelligence import (
            format_relationship_graph_for_analytics,
        )

        target_schema = state.get("target_schema") if isinstance(state, dict) else None
        connection_id = state.get("connection_id") if isinstance(state, dict) else None
        matching = (
            next(
                (
                    j
                    for j in job_store.list_jobs()
                    if j.target_schema == target_schema and j.relationship_graph is not None
                ),
                None,
            )
            if target_schema
            else next((j for j in job_store.list_jobs() if j.relationship_graph is not None), None)
        )
        if matching is None and connection_id:
            matching = await connection_intelligence_store.load(connection_id)
        if matching is None and target_schema:
            matching = connection_intelligence_store.find_by_schema(target_schema)
        if matching is not None and matching.relationship_graph is not None:
            schema_context = f"{schema_context}\n{format_relationship_graph_for_analytics(matching.relationship_graph)}"
            if matching.semantic_understanding is not None:
                from app.services.semantic_analytics import (
                    build_derived_business_metrics,
                    infer_required_tables_for_question,
                    plan_grain_and_fanout,
                )

                derived = build_derived_business_metrics(
                    matching.semantic_understanding,
                    matching.relationship_graph,
                    matching.business_rules_and_metrics,
                )
                if derived:
                    kpi_lines = ["\n=== DERIVED BUSINESS METRIC REGISTRY ==="]
                    for m in derived:
                        kpi_lines.append(
                            f"  - [{m.status}] {m.metric_id} (grain={m.grain}): {m.formula} (pre_agg={m.requires_pre_aggregation})"
                        )
                    schema_context = f"{schema_context}\n" + "\n".join(kpi_lines)
                q = state.get("question", "") if isinstance(state, dict) else ""
                if q:
                    req_tables = infer_required_tables_for_question(q, matching.semantic_understanding)
                    gplan = plan_grain_and_fanout(q, matching.semantic_understanding, matching.relationship_graph, req_tables)
                    schema_context = f"{schema_context}\n=== GRAIN & FANOUT PLAN ===\n{gplan.sql_guidance}"
    except Exception:
        pass

    return {
        "schema_context": schema_context
    }

from langchain_core.messages import SystemMessage, HumanMessage

from app.services.llm import llm
from app.schemas.sql import SQLDraft


sql_llm = llm.with_structured_output(SQLDraft)


async def generate_sql_node(state):

    previous_error = state.get("error")
    current_attempts = state.get("attempts", 0) + 1

    system_prompt = """
    You are an expert PostgreSQL data analyst.

    Your task is to convert natural language questions
    into accurate PostgreSQL SELECT queries.

    RULES:

    1. Only generate SELECT queries.
    2. Use only tables and columns present in the schema.
    3. Use correct foreign key relationships for JOINs.
    4. Never invent column names.
    5. Use PostgreSQL syntax.
    6. Never generate INSERT, UPDATE, DELETE or DDL.
    7. Do not assume business definitions that are not provided.
    8. If previous SQL failed, correct the specific error.
    9. Never claim that SQL has been executed.
    - Preserve every condition and constraint explicitly stated
  in the user's question.
- If the question specifies an order status, date range,
  customer, product category, or other filter, you MUST
  implement that filter in SQL.
- Never silently ignore a filter.
- Include relevant numerical measures in the SELECT clause,
  not just the entity being ranked.
- When ranking entities by a metric, return both the entity
  and the calculated metric.
- Identify the correct tables needed to implement all filters.

    Return structured output containing SQL and reasoning.
    """

    human_prompt = f"""
    DATABASE SCHEMA:

    {state['schema_context']}

    USER QUESTION:

    {state['question']}

    INTENT:
{state['intent']}

    PREVIOUS EXECUTION ERROR:

    {previous_error or "None"}

    Generate the best SQL query for this question.
    """

    response = await sql_llm.ainvoke([
        SystemMessage(content=system_prompt),
        HumanMessage(content=human_prompt)
    ])

    return {
        "sql_query": response.sql,
        "sql_reasoning": response.reasoning,
        "attempts": state.get("attempts", 0) + 1,
        "error": None
    }

from app.services.sql_validator import (
    validate_sql,
    SQLValidationError
)

async def verify_sql_node(state: AgentState):
    try:
        validate_sql_semantics(state["sql_query"], state.get("intent"))
        from app.services.connections.intelligence import connection_intelligence_store
        from app.services.ingestion.pipeline import job_store
        from app.services.semantic_analytics import validate_sql_against_semantics

        target_schema = state.get("target_schema") if isinstance(state, dict) else None
        connection_id = state.get("connection_id") if isinstance(state, dict) else None
        if target_schema or connection_id:
            matching = (
                next(
                    (j for j in job_store.list_jobs() if j.target_schema == target_schema),
                    None,
                )
                if target_schema
                else None
            )
            if matching is None and connection_id:
                matching = await connection_intelligence_store.load(connection_id)
            if matching is None and target_schema:
                matching = connection_intelligence_store.find_by_schema(target_schema)
            if matching is None or matching.relationship_graph is None:
                if " join " in state["sql_query"].lower():
                    raise SemanticValidationError(
                        f"Semantic SQL validation unavailable for target_schema='{target_schema}'; cross-table JOIN blocked (fail-closed)."
                    )
            else:
                validate_sql_against_semantics(
                    state["sql_query"],
                    matching.relationship_graph,
                    matching.business_rules_and_metrics,
                )
        return {"error": None}
    except SemanticValidationError as error:
        return {"error": str(error)}
    
async def validate_sql_node(state):

    try:

        validated_query = validate_sql(
            state["sql_query"]
        )

        return {
            "sql_query": validated_query,
            "error": None
        }

    except SQLValidationError as error:

        return {
            "error": str(error)
        }

import structlog

from app.services.sql_executor import execute_sql


logger = structlog.get_logger(__name__)


async def execute_sql_node(state):

    try:

        result = await execute_sql(
            state["sql_query"],
            target_schema=state.get("target_schema") if isinstance(state, dict) else None,
        )

        return {
            "query_result": result,
            "error": None
        }

    except Exception as error:

        logger.exception(
            "agent_sql_execution_failed"
        )

        return {
            "error": str(error),
            "query_result": None
        }
from langchain_core.messages import SystemMessage, HumanMessage


async def answer_node(state):

    result = state["query_result"]

    prompt = f"""
    USER QUESTION:

    {state['question']}

    EXECUTED SQL:

    {state['sql_query']}

    QUERY RESULTS:

    {result}

    Explain the findings clearly.

    RULES:

    1. Use only the supplied query results.
    2. Never invent numerical values.
    3. Explain what the query actually measures.
    4. Mention limitations or missing information.
    5. If no rows were returned, say so.
    """

    response = await llm.ainvoke([
        SystemMessage(
            content="You are a precise business data analyst."
        ),
        HumanMessage(content=prompt)
    ])

    content = response.content

    if isinstance(content, list):
        answer = "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    else:
        answer = content

    return {"final_answer": answer}

from app.schemas.intent import QueryIntent
from app.services.llm import llm

intent_llm = llm.with_structured_output(QueryIntent)
from langchain_core.messages import SystemMessage, HumanMessage
from app.agents.state import AgentState

async def extract_intent_node(state: AgentState):
    system_prompt = """
    You are a precise data analysis intent extractor. Convert the user's question into a structured QueryIntent based strictly on the provided database schema.

    RULES:
    1. Schema Grounding: Use ONLY exact table and column names present in the schema. Format group_by items as 'table.column'.
    2. Explicit Filters Only: Convert every explicitly stated condition into a filter (e.g., "completed orders" -> table='orders', column='status', operator='=', value='completed'). Never invent or assume filters not asked for.
    3. Clean Filter Values: Do NOT wrap string values in extra single or double quotes (use 'completed', not "'completed'"). Match the exact casing likely stored in the database.
    4. Date Ranges: Convert month/year constraints (e.g., "in October 2026") into two explicit filters using '>=' and '<' with YYYY-MM-DD format.
    5. Empty Lists: If no grouping or filtering is requested, return an empty list [] for `group_by` or `filters`.
    6. Ranking & Limits: If the user asks for "highest", "top", or "most", set sort_direction to 'DESC'. If they ask for "the single highest" or "which [singular]", set limit to 1.
    """

    human_prompt = f"""
    DATABASE SCHEMA:
    {state['schema_context']}

    USER QUESTION:
    {state['question']}
    """

    response = await intent_llm.ainvoke([
        SystemMessage(content=system_prompt),
        HumanMessage(content=human_prompt)
    ])

    return {
        "intent": response.model_dump(),
        "error": None
    }