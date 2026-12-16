
import asyncio
import json

from app.db.engine import analytics_reader_engine
from app.services.profiling.policy import ProfilingPolicy
from app.services.profiling.profiler import profile_database


async def main():

    policy = ProfilingPolicy(
        schemas=("public",),
        max_tables=200,
        max_columns_per_table=200,
        max_sampled_columns_per_table=40,
        sample_rows=1000,
        postgres_sample_percent=5.0,
    )

    profile = await profile_database(
        engine=analytics_reader_engine,
        policy=policy,
    )

    print(
        json.dumps(
            profile.model_dump(mode="json"),
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
