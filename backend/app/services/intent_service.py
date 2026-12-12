"""Application service for Phase 3 intent detection with privacy-safe logging."""

from app.config import Settings
from app.intent.detector import IntentDetectionExecution, IntentDetector
from app.services.llm_service import LLMService
from app.utils.logging import get_logger


class IntentService:
    """Coordinates query normalization, intent detection, and privacy-safe logging."""

    def __init__(self, llm_service: LLMService, settings: Settings) -> None:
        self._detector = IntentDetector(llm_service=llm_service, settings=settings)
        self._logger = get_logger("app.services.intent")

    async def detect_intent(
        self,
        query: str,
        *,
        context_summary: str | None = None,
    ) -> IntentDetectionExecution:
        """Detect intent and entities for a user query without logging full query text."""
        execution = await self._detector.detect(query, context_summary=context_summary)
        result = execution.result

        self._logger.info(
            "Intent detection completed",
            extra={
                "intent": result.intent.value,
                "is_supported": result.is_supported,
                "requires_clarification": result.requires_clarification,
                "is_low_confidence": result.is_low_confidence,
                "confidence": result.confidence,
                "missing_group_count": len(result.required_parameters_missing),
                "query_length": len(result.normalized_query),
                "latency_ms": execution.latency_ms,
                "provider": execution.provider,
                "model": execution.model,
            },
        )
        return execution
