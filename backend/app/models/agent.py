"""FastAPI request and response Pydantic schemas for Phase 4 agent endpoints."""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent.schemas import AgentResult
from app.intent.schemas import IntentInputError
from app.intent.validator import validate_and_normalize_query


class AgentChatRequest(BaseModel):
    """Input payload for POST /api/v1/agent/chat (permissions cannot be supplied by client)."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        min_length=1,
        max_length=4000,
        description="Natural-language user query (1 to 4000 characters).",
    )

    @field_validator("query")
    @classmethod
    def normalize_and_validate_query(cls, value: str) -> str:
        """Reject blank queries, enforce max length, and normalize whitespace."""
        try:
            return validate_and_normalize_query(value, max_length=4000)
        except IntentInputError as exc:
            raise ValueError(str(exc)) from exc


class AgentChatResponse(AgentResult):
    """Structured response returned by POST /api/v1/agent/chat."""
