from pydantic import BaseModel, Field


class SQLDraft(BaseModel):

    sql: str = Field(
        description="A single PostgreSQL SELECT query."
    )

    reasoning: str = Field(
        description="Brief explanation of the tables, joins and calculations used."
    )