"""Pure ASGI middleware for request context, security headers, streaming body limits, and 500 sanitization."""

from __future__ import annotations

import ipaddress
import re
import time
import uuid
from ipaddress import IPv4Network, IPv6Network

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.utils.logging import get_logger, reset_request_id, set_request_id

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_DOCS_PATHS = frozenset({"/docs", "/redoc", "/docs/oauth2-redirect"})
_API_CSP = "default-src 'none'; frame-ancestors 'none'"
_DOCS_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "frame-ancestors 'none'"
)
_GENERIC_500_DETAIL = "An internal server error occurred."


class _PayloadTooLargeError(StarletteHTTPException):
    """HTTPException(413) subclass so FastAPI's body parser re-raises it instead of 400."""

    def __init__(self) -> None:
        super().__init__(
            status_code=413,
            detail="Request body exceeds maximum allowed size.",
        )


def _is_trusted_https_request(
    scope: Scope,
    *,
    settings: Settings,
    trusted_networks: tuple[IPv4Network | IPv6Network, ...],
) -> bool:
    """Return True strictly when deployment/transport guarantees HTTPS (never blind forwarded headers)."""
    if settings.https_enforced:
        return True
    if scope.get("scheme") == "https":
        return True
    if not trusted_networks:
        return False

    client = scope.get("client")
    if not client or not isinstance(client, (tuple, list)) or not client[0]:
        return False
    try:
        client_ip = ipaddress.ip_address(str(client[0]))
    except ValueError:
        return False

    if not any(client_ip in net for net in trusted_networks):
        return False

    req_headers = Headers(scope=scope)
    forwarded_proto = req_headers.get("x-forwarded-proto", "").strip().lower()
    # Accept single exact 'https' value (or first hop when multi-hop from trusted proxy)
    first_proto = forwarded_proto.split(",")[0].strip() if forwarded_proto else ""
    return first_proto == "https"


def apply_security_headers(
    headers: MutableHeaders,
    *,
    path: str,
    request_id: str,
    is_production: bool,
    is_trusted_https: bool,
    hsts_include_subdomains: bool,
) -> None:
    """Apply hardened HTTP security headers and request correlation ID to response headers."""
    headers["X-Request-ID"] = request_id
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    headers["Referrer-Policy"] = "no-referrer"
    headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    headers["Content-Security-Policy"] = _DOCS_CSP if path in _DOCS_PATHS else _API_CSP

    if path.startswith("/api/"):
        headers["Cache-Control"] = "no-store"

    if is_production and is_trusted_https:
        hsts_value = (
            "max-age=31536000; includeSubDomains"
            if hsts_include_subdomains
            else "max-age=31536000"
        )
        headers["Strict-Transport-Security"] = hsts_value


class RequestContextAndSecurityMiddleware:
    """Outermost user ASGI middleware attaching X-Request-ID, security headers, and access logs."""

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self.app = app
        self._settings = settings
        self._logger = get_logger("app.http")
        self._trusted_networks: tuple[IPv4Network | IPv6Network, ...] = tuple(
            ipaddress.ip_network(entry, strict=False)
            for entry in settings.trusted_proxy_ips
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        req_headers = Headers(scope=scope)
        incoming_id = req_headers.get("x-request-id", "").strip()
        request_id = incoming_id if _SAFE_REQUEST_ID_RE.match(incoming_id) else str(uuid.uuid4())
        path = str(scope.get("path", ""))
        method = str(scope.get("method", ""))
        is_prod = self._settings.app_env == "production"
        trusted_https = _is_trusted_https_request(
            scope,
            settings=self._settings,
            trusted_networks=self._trusted_networks,
        )

        token = set_request_id(request_id)
        start_time = time.perf_counter()
        status_code: int | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                mutable_headers = MutableHeaders(scope=message)
                apply_security_headers(
                    mutable_headers,
                    path=path,
                    request_id=request_id,
                    is_production=is_prod,
                    is_trusted_https=trusted_https,
                    hsts_include_subdomains=self._settings.hsts_include_subdomains,
                )
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)
            self._logger.info(
                "HTTP request completed",
                extra={
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "latency_ms": elapsed_ms,
                    "request_id": request_id,
                },
            )
            reset_request_id(token)


class StreamingBodyLimitMiddleware:
    """Pure ASGI streaming body-size limiter checking Content-Length and actual received chunks."""

    def __init__(self, app: ASGIApp, *, max_body_size: int) -> None:
        self.app = app
        self._max_body_size = int(max_body_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Parse and validate Content-Length before reading any request chunks.
        raw_cl_values = [
            value.decode("latin-1").strip()
            for name, value in scope.get("headers", ())
            if name.lower() == b"content-length"
        ]
        if raw_cl_values:
            if len(set(raw_cl_values)) > 1:
                resp = JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
                await resp(scope, receive, send)
                return
            try:
                declared_len = int(raw_cl_values[0])
            except ValueError:
                resp = JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
                await resp(scope, receive, send)
                return
            if declared_len < 0:
                resp = JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
                await resp(scope, receive, send)
                return
            if declared_len > self._max_body_size:
                resp = JSONResponse(
                    status_code=413,
                    content={"detail": "Request body exceeds maximum allowed size."},
                )
                await resp(scope, receive, send)
                return

        bytes_received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                bytes_received += len(chunk)
                if bytes_received > self._max_body_size:
                    raise _PayloadTooLargeError()
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _PayloadTooLargeError:
            if response_started:
                return
            resp = JSONResponse(
                status_code=413,
                content={"detail": "Request body exceeds maximum allowed size."},
            )
            await resp(scope, receive, send)


class UnhandledExceptionSanitizerMiddleware:
    """Innermost user ASGI middleware converting unexpected errors into safe 500 JSON inside CORS."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._logger = get_logger("app.errors")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception:
            self._logger.error(
                "Unhandled HTTP request error",
                extra={
                    "method": str(scope.get("method", "")),
                    "path": str(scope.get("path", "")),
                },
                exc_info=True,
            )
            if response_started:
                raise
            resp = JSONResponse(
                status_code=500,
                content={"detail": _GENERIC_500_DETAIL},
            )
            await resp(scope, receive, send)
