
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProfilingPolicy:
    """
    Immutable resource and privacy policy for one profiling run.
    """

    schemas: tuple[str, ...] = ("public",)

    max_tables: int = 200
    max_columns_per_table: int = 200

    max_sampled_columns_per_table: int = 40
    sample_rows: int = 1_000
    postgres_sample_percent: float = 5.0

    statement_timeout_ms: int = 15_000
    lock_timeout_ms: int = 3_000

    include_views: bool = False

    def __post_init__(self):
        if not self.schemas:
            raise ValueError("At least one schema must be configured.")

        if self.max_tables < 1 or self.max_columns_per_table < 1:
            raise ValueError("Table and column limits must be positive.")

        if self.sample_rows < 1:
            raise ValueError("sample_rows must be positive.")

        if not 0 < self.postgres_sample_percent <= 100:
            raise ValueError("Sampling percentage must be between 0 and 100.")

        if self.statement_timeout_ms < 1 or self.lock_timeout_ms < 1:
            raise ValueError("Database timeouts must be positive.")
