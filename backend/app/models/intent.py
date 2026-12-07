"""Pydantic API request and response models for Phase 3 intent detection."""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.intent.schemas import IntentDetectionResult, IntentInputError
from app.intent.validator import validate_and_normalize_query
from app.llm.schemas import LLMUsage


class IntentDetectRequest(BaseModel):
    """Input payload for POST /api/v1/intent/detect."""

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


class IntentDetectResponse(IntentDetectionResult):
    """API response combining validated intent analysis with safe LLM telemetry."""

    provider: str
    model: str
    latency_ms: float
    usage: LLMUsage | None = None
