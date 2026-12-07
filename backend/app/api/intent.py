"""API router for Phase 3 intent detection protected by Phase 6 GuardrailsService."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.abuse_protection import enforce_public_abuse_protection
from app.api.dependencies import (
    acquire_route_concurrency_permit,
    get_guardrails_service,
    get_intent_execution_context,
    map_llm_error_to_http,
)
from app.config import Settings, get_settings
from app.guardrails.service import GuardrailsService
from app.intent.schemas import IntentInputError
from app.llm.exceptions import LLMError
from app.models.intent import IntentDetectRequest, IntentDetectResponse
from app.services.intent_service import IntentService
from app.skills.schemas import ExecutionContext
from app.utils.logging import sanitize_log_text

router = APIRouter(prefix="/api/v1/intent", tags=["Intent Detection"])


def get_intent_service(request: Request) -> IntentService:
    """Return the lifecycle-managed IntentService singleton from application state."""
    intent_service: IntentService | None = getattr(request.app.state, "intent_service", None)
    if intent_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Intent detection service is unavailable because LLM is not configured.",
        )
    return intent_service


@router.post(
    "/detect",
    response_model=IntentDetectResponse,
    summary="Detect User Intent and Entities",
    description=(
        "Classify a natural-language query against INTENT_CATALOG, extract canonical "
        "entities, and determine missing parameters or clarification needs. "
        "Does not select skills or authorize tool execution."
    ),
)
async def detect_intent_endpoint(
    payload: IntentDetectRequest,
    request: Request,
    intent_service: IntentService = Depends(get_intent_service),
    guardrails: GuardrailsService = Depends(get_guardrails_service),
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_intent_execution_context),
) -> IntentDetectResponse:
    """Screen input via GuardrailsService, detect intent, and sanitize returned text fields."""
    await enforce_public_abuse_protection(request, settings)
    sem = await acquire_route_concurrency_permit(
        request,
        attr_name="intent_concurrency_semaphore",
        limit=settings.max_concurrent_intent_requests,
        timeout_seconds=0.25,
    )
    try:
        async def _execute_intent() -> IntentDetectResponse:
            try:
                input_decision = await guardrails.screen_input(payload.query, context)
            except IntentInputError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=sanitize_log_text(str(exc)),
                ) from exc

            if input_decision.action == "block":
                blocked_intent = guardrails.build_blocked_input_intent_result(
                    input_decision.category
                )
                return IntentDetectResponse.model_validate(
                    {
                        **blocked_intent.model_dump(),
                        "provider": "guardrails",
                        "model": "policy",
                        "latency_ms": 0.0,
                        "usage": None,
                    }
                )

            try:
                execution = await intent_service.detect_intent(input_decision.sanitized_query)
            except IntentInputError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=sanitize_log_text(str(exc)),
                ) from exc
            except LLMError as exc:
                raise map_llm_error_to_http(exc) from exc

            safe_result = guardrails.sanitize_intent_result(execution.result)
            return IntentDetectResponse.model_validate(
                {
                    **safe_result.model_dump(),
                    "provider": execution.provider,
                    "model": execution.model,
                    "latency_ms": execution.latency_ms,
                    "usage": execution.usage,
                }
            )

        try:
            return await asyncio.wait_for(
                _execute_intent(),
                timeout=settings.intent_request_timeout_seconds,
            )
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Intent detection request exceeded the maximum allowed execution time.",
            ) from None
    finally:
        sem.release()
