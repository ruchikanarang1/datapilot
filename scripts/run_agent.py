import asyncio
import json

from app.agents.graph import agent


async def main():
    initial_state = {
        "question": (
            "Which customer has spent the most money on completed orders? Show their name and total spending."
        ),
        "schema_context": "",
        "intent": None,
        "sql_query": "",
        "sql_reasoning": "",
        "query_result": None,
        "error": None,
        "attempts": 0,
        "final_answer": "",
    }

    result = await agent.ainvoke(initial_state)

    print("\nEXTRACTED INTENT:")
    print(
        json.dumps(
            result["intent"],
            indent=4,
            default=str,
        )
    )

    print("\nGENERATED SQL:")
    print(result["sql_query"])

    print("\nQUERY RESULTS:")
    print(
        json.dumps(
            result["query_result"],
            indent=4,
            default=str,
        )
    )

    print("\nFINAL ANSWER:")
    print(result["final_answer"])


if __name__ == "__main__":
    asyncio.run(main())