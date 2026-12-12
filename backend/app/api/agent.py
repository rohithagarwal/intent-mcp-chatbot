"""API router for the Phase 4 custom Skill-Based Agent."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.agent.orchestrator import SkillBasedAgent
from app.agent.schemas import PlanValidationError
from app.api.abuse_protection import enforce_public_abuse_protection
from app.api.dependencies import (
    acquire_route_concurrency_permit,
    get_request_execution_context,
    map_llm_error_to_http,
)
from app.config import Settings, get_settings
from app.intent.schemas import IntentInputError
from app.llm.exceptions import LLMError
from app.mcp.exceptions import MCPBackpressureError
from app.models.agent import AgentChatRequest, AgentChatResponse
from app.skills.registry import SkillRegistry
from app.skills.schemas import ExecutionContext, SkillMetadata
from app.utils.logging import get_logger, sanitize_log_text

router = APIRouter(prefix="/api/v1/agent", tags=["Skill-Based Agent"])
_logger = get_logger("app.api.agent")


def get_skill_based_agent(request: Request) -> SkillBasedAgent:
    """Return the lifecycle-managed SkillBasedAgent from application state."""
    agent: SkillBasedAgent | None = getattr(request.app.state, "agent", None)
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Skill-Based Agent is unavailable because LLM is not configured.",
        )
    return agent


def get_skill_registry(request: Request) -> SkillRegistry:
    """Return the SkillRegistry initialized on application state."""
    registry: SkillRegistry | None = getattr(request.app.state, "skill_registry", None)
    if registry is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Skill registry is not initialized.",
        )
    return registry


@router.get(
    "/skills",
    response_model=list[SkillMetadata],
    summary="List Registered Skills",
    description="Return metadata for all skills currently registered in SkillRegistry.",
)
async def list_registered_skills(
    registry: SkillRegistry = Depends(get_skill_registry),
) -> list[SkillMetadata]:
    """Expose registered skill metadata without executing any skills."""
    return registry.list_metadata()


@router.post(
    "/chat",
    response_model=AgentChatResponse,
    summary="Chat via Custom Skill-Based Agent",
    description=(
        "Detect user intent, deterministically select skills, enforce backend "
        "deny-by-default permissions, execute skills with tracing, and synthesize "
        "a grounded response."
    ),
)
async def agent_chat_endpoint(
    payload: AgentChatRequest,
    request: Request,
    agent: SkillBasedAgent = Depends(get_skill_based_agent),
    settings: Settings = Depends(get_settings),
    context: ExecutionContext = Depends(get_request_execution_context),
) -> AgentChatResponse:
    """Execute one query through the custom Skill-Based Agent."""
    await enforce_public_abuse_protection(request, settings)
    sem = await acquire_route_concurrency_permit(
        request,
        attr_name="agent_concurrency_semaphore",
        limit=settings.max_concurrent_agent_requests,
        timeout_seconds=0.25,
    )
    try:
        try:
            result = await asyncio.wait_for(
                agent.handle_query(payload.query, context),
                timeout=settings.agent_request_timeout_seconds,
            )
        except asyncio.TimeoutError:
            _logger.warning(
                "Agent request exceeded execution deadline",
                extra={"timeout_seconds": settings.agent_request_timeout_seconds},
            )
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Agent request exceeded the maximum allowed execution time.",
            ) from None
        except MCPBackpressureError:
            _logger.warning("Agent request rejected due to MCP backpressure")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Downstream MCP service is temporarily busy. Please retry shortly.",
                headers={"Retry-After": "2"},
            ) from None
        except IntentInputError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=sanitize_log_text(str(exc)),
            ) from exc
        except PlanValidationError:
            _logger.error("Agent plan validation failed", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Request planning failed due to an internal validation error.",
            ) from None
        except LLMError as exc:
            raise map_llm_error_to_http(exc) from exc

        return AgentChatResponse.model_validate(result.model_dump())
    finally:
        sem.release()


@router.post(
    "/context/reset",
    summary="Reset Conversational Context",
    description="Clear conversational memory for the current caller session.",
)
async def reset_conversation_context(
    request: Request,
    context: ExecutionContext = Depends(get_request_execution_context),
) -> dict[str, bool]:
    """Clear session-scoped conversational context for a fresh conversation."""
    agent: SkillBasedAgent | None = getattr(request.app.state, "agent", None)
    if agent is not None and hasattr(agent, "context_store"):
        agent.context_store.clear(context.principal_id or "local-demo")
    return {"cleared": True}
