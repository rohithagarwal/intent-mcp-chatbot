"""Anonymous demo-session lifecycle endpoints for public, no-login demonstration access."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from app.api.abuse_protection import extract_client_ip, InMemoryRateLimiter, parse_trusted_networks
from app.config import Settings, get_settings
from app.security.demo_session import issue_demo_session, verify_demo_session_token

router = APIRouter(prefix="/api/v1/session", tags=["Demo Session"])


class DemoSessionResponse(BaseModel):
    """Issued or active anonymous demo session payload."""

    session_id: str
    token: str | None = None
    expires_at: datetime
    ttl_seconds: int | None = None
    mode: Literal["public_demo"] = "public_demo"
    synthetic_data: bool = True


def _ensure_demo_session_available(settings: Settings) -> None:
    if not settings.demo_session_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Anonymous demo sessions are not enabled.",
        )


async def _enforce_session_mint_limit(request: Request, settings: Settings) -> None:
    if not settings.rate_limit_enabled:
        return
    trusted_networks = getattr(request.app.state, "trusted_proxy_networks", None)
    if trusted_networks is None:
        trusted_networks = parse_trusted_networks(settings.trusted_proxy_ips)
    client_ip = extract_client_ip(request, trusted_networks)
    limiter: InMemoryRateLimiter | None = getattr(request.app.state, "session_mint_limiter", None)
    if limiter is None:
        limiter = InMemoryRateLimiter(requests_per_minute=20, burst=10)
        request.app.state.session_mint_limiter = limiter
    allowed, retry_after = await limiter.check_limit(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many demo session requests. Please retry shortly.",
            headers={"Retry-After": str(retry_after)},
        )


@router.post(
    "/demo",
    response_model=DemoSessionResponse,
    summary="Create Anonymous Demo Session",
    description="Issue a short-lived, cryptographically signed anonymous demo session token.",
)
async def create_demo_session(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> DemoSessionResponse:
    _ensure_demo_session_available(settings)
    await _enforce_session_mint_limit(request, settings)
    issued = issue_demo_session(request, settings)
    return DemoSessionResponse(
        session_id=issued.session_id,
        token=issued.token,
        expires_at=issued.expires_at,
        ttl_seconds=issued.ttl_seconds,
    )


@router.get(
    "/demo",
    response_model=DemoSessionResponse,
    summary="Inspect Active Demo Session",
    description="Verify the caller's signed anonymous demo session token and return its expiry.",
)
async def inspect_demo_session(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> DemoSessionResponse:
    _ensure_demo_session_available(settings)
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid demo session token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    sid, expires_at = verify_demo_session_token(token.strip(), request, settings)
    return DemoSessionResponse(
        session_id=sid,
        expires_at=expires_at,
        ttl_seconds=settings.demo_session_ttl_seconds,
    )


@router.post(
    "/demo/reset",
    response_model=DemoSessionResponse,
    summary="Reset Anonymous Demo Session",
    description="Clear non-sent drafts for the current demo session (if valid) and issue a fresh session.",
)
async def reset_demo_session(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> DemoSessionResponse:
    _ensure_demo_session_available(settings)
    await _enforce_session_mint_limit(request, settings)

    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        try:
            sid, _ = verify_demo_session_token(token.strip(), request, settings)
            owner = f"demo-session#{sid}"
            email_service = getattr(request.app.state, "email_assistant", None)
            if email_service is not None:
                for draft in email_service.list(owner):
                    if draft.status != "sent":
                        try:
                            email_service.delete(draft.id, owner, actor_principal=owner)
                        except Exception:
                            pass
            timesheet_service = getattr(request.app.state, "timesheet_service", None)
            if timesheet_service is not None:
                try:
                    timesheet_service.cleanup_session(owner)
                except Exception:
                    pass
            agent = getattr(request.app.state, "agent", None)
            if agent is not None and hasattr(agent, "context_store"):
                agent.context_store.clear(owner)
        except HTTPException:
            # Expired/invalid prior token still allows issuing a clean fresh demo session.
            pass

    issued = issue_demo_session(request, settings)
    return DemoSessionResponse(
        session_id=issued.session_id,
        token=issued.token,
        expires_at=issued.expires_at,
        ttl_seconds=issued.ttl_seconds,
    )
