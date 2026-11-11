from pydantic import BaseModel, Field
from typing import Literal


class QueryFilter(BaseModel):
    table: str = Field(description="Database table containing the filter column.")
    column: str = Field(description="Column used to filter the data.")
    operator: Literal["=", "!=", ">", "<", ">=", "<=", "LIKE", "IN"]
    value: str = Field(description="Value or comma-separated values to filter by.")


class QueryIntent(BaseModel):
    entity: str = Field(description="The entity the user wants to analyze.")
    metric: str = Field(description="The numerical metric being measured.")
    aggregation: str = Field(description="Aggregation such as SUM, COUNT, AVG, MIN, MAX.")
    group_by: list[str] = Field(description="Dimensions used to group the data.")
    filters: list[QueryFilter] = Field(
        default_factory=list,
        description="Explicit filters required by the user's question."
    )
    sort_direction: Literal["ASC", "DESC"] | None = None
    limit: int | None = None