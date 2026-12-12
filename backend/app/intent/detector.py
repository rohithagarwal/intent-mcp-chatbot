"""Intent detector using the existing LLMService and deterministic validation."""

from dataclasses import dataclass

from app.config import Settings
from app.intent.prompts import build_intent_messages
from app.intent.schemas import IntentDetectionResult, LLMIntentOutput
from app.intent.validator import validate_and_normalize_query, validate_intent_output
from app.llm.schemas import LLMUsage
from app.services.llm_service import LLMService


@dataclass(frozen=True)
class IntentDetectionExecution:
    """Internal result bundling validated intent data with LLM call telemetry."""

    result: IntentDetectionResult
    provider: str
    model: str
    latency_ms: float
    usage: LLMUsage | None = None


class IntentDetector:
    """Classify user queries using the shared LLMService and deterministic rules."""

    def __init__(self, llm_service: LLMService, settings: Settings) -> None:
        self._llm_service = llm_service
        self._min_confidence = settings.intent_min_confidence
        self._temperature = settings.intent_llm_temperature
        self._max_query_length = settings.intent_max_query_length

    async def detect(
        self,
        raw_query: str,
        *,
        context_summary: str | None = None,
    ) -> IntentDetectionExecution:
        """Validate input, call Gemini via LLMService, and deterministically validate output."""
        normalized_query = validate_and_normalize_query(
            raw_query,
            max_length=self._max_query_length,
        )
        messages = build_intent_messages(normalized_query, context_summary=context_summary)

        structured_result = await self._llm_service.generate_structured(
            messages=messages,
            response_schema=LLMIntentOutput,
            temperature=self._temperature,
        )

        validated = validate_intent_output(
            normalized_query=normalized_query,
            llm_output=structured_result.data,
            min_confidence=self._min_confidence,
        )
        return IntentDetectionExecution(
            result=validated,
            provider=structured_result.provider,
            model=structured_result.model,
            latency_ms=structured_result.latency_ms,
            usage=structured_result.usage,
        )
