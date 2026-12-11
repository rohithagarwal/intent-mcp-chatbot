"""Fail-closed OIDC bearer-token validation for authenticated request contexts."""
from __future__ import annotations

import time
from typing import Any

import httpx
import jwt
from fastapi import HTTPException, Request, status

from app.config import Settings
from app.skills.schemas import ExecutionContext
from app.utils.logging import get_request_id
import uuid


def oidc_is_configured(settings: Settings) -> bool:
    return bool(settings.oidc_issuer and settings.oidc_audience and settings.oidc_jwks_url)


async def resolve_oidc_execution_context(request: Request, settings: Settings) -> ExecutionContext:
    """Verify signature, issuer, audience and time claims before deriving a principal."""
    if not oidc_is_configured(settings):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Authenticated identity is not configured.")
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "A valid bearer token is required.", headers={"WWW-Authenticate": "Bearer"})

    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        algorithm = header.get("alg")
        if not isinstance(kid, str) or algorithm not in {"RS256", "ES256", "EdDSA"}:
            raise jwt.InvalidTokenError("unsupported signing key")
        cache = getattr(request.app.state, "oidc_jwks_cache", None)
        if cache is None or cache["expires_at"] <= time.monotonic():
            transport = getattr(request.app.state, "oidc_http_transport", None)
            async with httpx.AsyncClient(timeout=5.0, transport=transport, follow_redirects=False) as client:
                response = await client.get(settings.oidc_jwks_url)
                response.raise_for_status()
                document = response.json()
            if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
                raise jwt.InvalidTokenError("invalid JWKS")
            cache = {"keys": document["keys"], "expires_at": time.monotonic() + 300}
            request.app.state.oidc_jwks_cache = cache
        jwk = next((item for item in cache["keys"] if item.get("kid") == kid), None)
        if jwk is None:
            # Fail closed for an unknown key; the short cache expires in five minutes.
            request.app.state.oidc_jwks_cache = None
            raise jwt.InvalidTokenError("unknown signing key")
        key = jwt.PyJWK.from_dict(jwk, algorithm=algorithm).key
        claims: dict[str, Any] = jwt.decode(
            token,
            key=key,
            algorithms=[algorithm],
            audience=settings.oidc_audience,
            issuer=settings.oidc_issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=30,
        )
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 200:
            raise jwt.InvalidTokenError("invalid subject")
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, jwt.PyJWTError, KeyError, TypeError) as exc:
        # Avoid leaking token contents, JWKS responses, or provider details.
        if isinstance(exc, (httpx.HTTPError,)):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Identity verification is temporarily unavailable.") from exc
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bearer token validation failed.", headers={"WWW-Authenticate": "Bearer"}) from exc

    # Permissions are assigned by trusted backend configuration, never by client input.
    return ExecutionContext(
        request_id=get_request_id() or str(uuid.uuid4()),
        granted_permissions=settings.resolve_agent_permissions(),
        principal_id=f"{settings.oidc_issuer}#{subject}",
        authenticated=True,
    )
