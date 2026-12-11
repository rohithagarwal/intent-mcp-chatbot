"""Cryptographically signed anonymous demo-session tokens for public, no-login access."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
import secrets
import time
import uuid

from fastapi import HTTPException, Request, status
import jwt

from app.config import Settings
from app.skills.schemas import ExecutionContext
from app.utils.logging import get_request_id

DEMO_SESSION_ISSUER = "intent-mcp-demo-session"
DEMO_SESSION_AUDIENCE = "intent-mcp-demo"
_SID_RE = re.compile(r"^demo_[0-9a-f]{32}$")


@dataclass(frozen=True, slots=True)
class DemoSessionTokenPayload:
    """Issued anonymous demo session metadata and signed bearer token."""

    session_id: str
    token: str
    expires_at: datetime
    ttl_seconds: int


def _resolve_signing_secret(request: Request, settings: Settings) -> str:
    if settings.demo_session_secret is not None:
        return settings.demo_session_secret.get_secret_value()
    if settings.app_env == "production":
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Demo session signing secret is not configured.",
        )
    ephemeral: str | None = getattr(request.app.state, "_ephemeral_demo_session_secret", None)
    if not ephemeral:
        ephemeral = secrets.token_urlsafe(32)
        request.app.state._ephemeral_demo_session_secret = ephemeral
    return ephemeral


def issue_demo_session(request: Request, settings: Settings) -> DemoSessionTokenPayload:
    """Mint a new server-generated, cryptographically signed anonymous demo session."""
    secret = _resolve_signing_secret(request, settings)
    session_id = f"demo_{uuid.uuid4().hex}"
    now = int(time.time())
    exp = now + settings.demo_session_ttl_seconds
    token = jwt.encode(
        {
            "sid": session_id,
            "iat": now,
            "exp": exp,
            "iss": DEMO_SESSION_ISSUER,
            "aud": DEMO_SESSION_AUDIENCE,
            "typ": "demo_session",
        },
        secret,
        algorithm="HS256",
    )
    return DemoSessionTokenPayload(
        session_id=session_id,
        token=token,
        expires_at=datetime.fromtimestamp(exp, tz=timezone.utc),
        ttl_seconds=settings.demo_session_ttl_seconds,
    )


def verify_demo_session_token(
    token: str,
    request: Request,
    settings: Settings,
) -> tuple[str, datetime]:
    """Validate signature, issuer, audience, type, and expiration of a demo session token."""
    secret = _resolve_signing_secret(request, settings)
    try:
        claims = jwt.decode(
            token,
            key=secret,
            algorithms=["HS256"],
            audience=DEMO_SESSION_AUDIENCE,
            issuer=DEMO_SESSION_ISSUER,
            options={"require": ["exp", "iat", "iss", "aud", "sid", "typ"]},
            leeway=15,
        )
        if claims.get("typ") != "demo_session":
            raise jwt.InvalidTokenError("invalid token type")
        sid = claims.get("sid")
        if not isinstance(sid, str) or not _SID_RE.match(sid):
            raise jwt.InvalidTokenError("invalid session identifier")
        exp = int(claims["exp"])
    except HTTPException:
        raise
    except (jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Demo session token is invalid or expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    return sid, datetime.fromtimestamp(exp, tz=timezone.utc)


def resolve_demo_session_execution_context(
    request: Request,
    settings: Settings,
) -> ExecutionContext:
    """Derive a server-controlled ExecutionContext from a verified anonymous demo token."""
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "A valid demo session token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    sid, _ = verify_demo_session_token(token.strip(), request, settings)
    return ExecutionContext(
        request_id=get_request_id() or str(uuid.uuid4()),
        granted_permissions=settings.resolve_agent_permissions(),
        principal_id=f"demo-session#{sid}",
        authenticated=True,
    )
