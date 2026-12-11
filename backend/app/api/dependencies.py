"""Shared FastAPI dependencies, pluggable identity hook, and LLM HTTP error helpers."""

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import uuid

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings, get_settings
from app.guardrails.service import GuardrailsService
from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMError,
    LLMMalformedResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.services.llm_service import LLMService
from app.skills.schemas import ExecutionContext
from app.security.demo_session import resolve_demo_session_execution_context
from app.security.oidc import oidc_is_configured, resolve_oidc_execution_context
from app.utils.logging import get_request_id, sanitize_log_text


ExecutionContextResolver = Callable[
    [Request, Settings],
    ExecutionContext | Awaitable[ExecutionContext],
]


def resolve_demo_execution_context(
    request: Request,
    settings: Settings,
) -> ExecutionContext:
    """Build server-side ExecutionContext for controlled local demo without client trust."""
    del request  # Client headers/cookies are intentionally ignored in demo mode.
    return ExecutionContext(
        request_id=get_request_id() or str(uuid.uuid4()),
        granted_permissions=settings.resolve_agent_permissions(),
    )


async def get_request_execution_context(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> ExecutionContext:
    """Pluggable server-side ExecutionContext dependency for future identity integration."""
    custom_resolver: ExecutionContextResolver | None = getattr(
        request.app.state,
        "execution_context_resolver",
        None,
    )
    if callable(custom_resolver):
        resolved = custom_resolver(request, settings)
        if inspect.isawaitable(resolved):
            resolved = await resolved
        if not isinstance(resolved, ExecutionContext):
            raise RuntimeError("Custom execution_context_resolver must return ExecutionContext.")
        return resolved
    if settings.demo_session_enabled:
        return resolve_demo_session_execution_context(request, settings)
    if oidc_is_configured(settings):
        return await resolve_oidc_execution_context(request, settings)
    if settings.app_env in {"production", "staging"}:
        # Preserve existing server-configured permissions for non-email skills.
        # Email operations separately require an authenticated principal and are
        # disabled in production unless both OIDC and durable PostgreSQL are set.
        return ExecutionContext(
            request_id=get_request_id() or str(uuid.uuid4()),
            granted_permissions=settings.resolve_agent_permissions(),
            authenticated=False,
        )
    return resolve_demo_execution_context(request, settings)


async def get_intent_execution_context(request: Request) -> ExecutionContext:
    """Return zero-permission ExecutionContext for read-only intent classification."""
    del request
    return ExecutionContext(
        request_id=get_request_id() or str(uuid.uuid4()),
        granted_permissions=frozenset(),
    )


async def acquire_route_concurrency_permit(
    request: Request,
    *,
    attr_name: str,
    limit: int,
    timeout_seconds: float = 0.25,
) -> asyncio.Semaphore:
    """Acquire a lifespan-managed concurrency permit cleanly or fail fast with HTTP 503."""
    sem: asyncio.Semaphore | None = getattr(request.app.state, attr_name, None)
    if sem is None:
        sem = asyncio.Semaphore(limit)
        setattr(request.app.state, attr_name, sem)
    try:
        await asyncio.wait_for(sem.acquire(), timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service is temporarily at maximum concurrent request capacity. Please retry shortly.",
            headers={"Retry-After": "2"},
        ) from exc
    return sem


def get_llm_service(request: Request) -> LLMService:
    """Return the lifecycle-managed LLMService singleton from application state."""
    llm_service: LLMService | None = getattr(request.app.state, "llm_service", None)
    if llm_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM service is not configured.",
        )
    return llm_service


def get_guardrails_service(request: Request) -> GuardrailsService:
    """Return the lifecycle-managed GuardrailsService singleton from application state."""
    guardrails: GuardrailsService | None = getattr(request.app.state, "guardrails", None)
    if guardrails is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Guardrails service is unavailable.",
        )
    return guardrails


def map_llm_error_to_http(exc: LLMError) -> HTTPException:
    """Convert normalized LLM errors to safe HTTP status codes without leaking diagnostics."""
    if isinstance(exc, LLMConfigurationError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=sanitize_log_text(exc.message),
        )
    if isinstance(exc, LLMRateLimitError):
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="LLM provider rate limit exceeded. Please retry shortly.",
        )
    if isinstance(exc, LLMTimeoutError):
        return HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="LLM provider request timed out.",
        )
    if isinstance(exc, LLMAuthenticationError):
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM provider authentication failed.",
        )
    if isinstance(exc, LLMMalformedResponseError):
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM provider returned a malformed response.",
        )
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="LLM provider error encountered.",
    )
