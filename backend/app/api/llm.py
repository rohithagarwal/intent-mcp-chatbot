"""Development-only API router for verifying Phase 2 LLM integration."""

from fastapi import APIRouter, Depends

from app.api.dependencies import get_llm_service, map_llm_error_to_http
from app.llm.exceptions import LLMError
from app.llm.schemas import LLMMessage
from app.models.llm import (
    LLMTestPromptRequest,
    LLMTestPromptResponse,
    StructuredSampleOutput,
)
from app.services.llm_service import LLMService

router = APIRouter(prefix="/api/v1/llm", tags=["LLM (Development Only)"])


@router.post(
    "/test",
    response_model=LLMTestPromptResponse,
    summary="Test LLM Prompt (Development Only)",
    description=(
        "Send a plain or structured prompt to the configured LLM provider. "
        "Mounted only when APP_ENV=development."
    ),
)
async def test_llm_prompt(
    payload: LLMTestPromptRequest,
    llm_service: LLMService = Depends(get_llm_service),
) -> LLMTestPromptResponse:
    """Execute a plain or structured generation check through LLMService."""
    messages: list[LLMMessage] = []
    if payload.system_instruction:
        messages.append(LLMMessage(role="system", content=payload.system_instruction))
    messages.append(LLMMessage(role="user", content=payload.prompt))

    try:
        if payload.structured:
            result = await llm_service.generate_structured(
                messages=messages,
                response_schema=StructuredSampleOutput,
                temperature=payload.temperature,
            )
            return LLMTestPromptResponse(
                provider=result.provider,
                model=result.model,
                structured=True,
                structured_data=result.data,
                usage=result.usage,
                latency_ms=result.latency_ms,
                finish_reason=result.finish_reason,
            )

        result_text = await llm_service.generate_text(
            messages=messages,
            temperature=payload.temperature,
        )
        return LLMTestPromptResponse(
            provider=result_text.provider,
            model=result_text.model,
            structured=False,
            content=result_text.content,
            usage=result_text.usage,
            latency_ms=result_text.latency_ms,
            finish_reason=result_text.finish_reason,
        )
    except LLMError as exc:
        raise map_llm_error_to_http(exc) from exc
