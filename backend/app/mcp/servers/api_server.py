"""Read-only REST API MCP server with DNS-rebinding and SSRF protections.

Exposes ONLY `api_get_customer_activity` against a single fixed, pre-approved HTTPS
endpoint with:
- Exact hostname and path allowlisting (no wildcards, no IP literals, no userinfo)
- Redirects disabled (`follow_redirects=False` and 3xx rejection)
- DNS-rebinding elimination via a custom `httpcore.AsyncNetworkBackend` that resolves DNS
  once per TCP connect, validates every resolved IPv4/IPv6 address against private,
  loopback, link-local, metadata, CGNAT, multicast, reserved, and unspecified ranges, and
  connects the socket directly to the validated pinned IP without a second DNS lookup
- Bounded timeouts, streamed byte-size caps, and strict Pydantic input/output validation.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import ssl
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

import httpcore
import httpx
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.skills.schemas import CustomerActivityRecord, CustomerProfileRecord

_MAX_PARAM_LENGTH = 100
_SENSITIVE_HEADER_RE = re.compile(r"(?i)(Bearer\s+[^\s,;\"']+|token\s*[:=]\s*[^\s,;\"']+)")
_CGNAT_V4_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_METADATA_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)


class SSRFValidationError(ValueError):
    """Raised when an API target or resolved network destination fails SSRF policy."""


class ApprovedAPIResponse(BaseModel):
    """Strict response schema validated for upstream CRM API payloads."""

    model_config = ConfigDict(extra="forbid")

    customer: CustomerProfileRecord | None = None
    activities: list[CustomerActivityRecord] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ApprovedAPIEndpoint:
    """Validated, immutable destination for the single approved CRM endpoint."""

    scheme: str
    host: str
    port: int
    path: str
    url: str


def is_ip_literal(host: str) -> bool:
    """Return True if host is an IPv4/IPv6 literal (or contains an IPv6 scope zone)."""
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        return True
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def validate_public_ip(raw_ip: str) -> str:
    """Validate that a resolved IP is globally routable and non-private/non-metadata."""
    cleaned = raw_ip.strip()
    if "%" in cleaned:
        raise SSRFValidationError("Blocked scoped IPv6 link-local destination.")

    try:
        parsed = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise SSRFValidationError(f"Invalid resolved IP address '{raw_ip}'.") from exc

    # Unwrap IPv4-mapped IPv6 addresses (e.g., ::ffff:127.0.0.1) before checks.
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped

    if parsed in _METADATA_IPS:
        raise SSRFValidationError(f"Blocked cloud metadata IP destination '{parsed}'.")

    if isinstance(parsed, ipaddress.IPv4Address) and parsed in _CGNAT_V4_NETWORK:
        raise SSRFValidationError(f"Blocked CGNAT IP destination '{parsed}'.")

    if (
        parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
        or (isinstance(parsed, ipaddress.IPv6Address) and parsed.is_site_local)
        or not parsed.is_global
    ):
        raise SSRFValidationError(f"Blocked non-global destination IP '{parsed}'.")

    return str(parsed)


def validate_allowed_hosts(hosts: Sequence[str]) -> frozenset[str]:
    """Validate exact hostname allowlist entries (rejecting wildcards and IP literals)."""
    normalized: set[str] = set()
    for raw in hosts:
        host = str(raw).strip().lower()
        if not host:
            continue
        if any(ch in host for ch in ("*", "/", "\\", ":", "@", "?", "#")) or any(
            ch.isspace() for ch in host
        ):
            raise SSRFValidationError(f"Invalid allowlisted hostname '{raw}'.")
        if is_ip_literal(host):
            raise SSRFValidationError(f"IP literals are not permitted in allowlist: '{raw}'.")
        normalized.add(host)

    if not normalized:
        raise SSRFValidationError("At least one exact allowlisted API hostname is required.")
    return frozenset(normalized)


def validate_approved_endpoint(
    *,
    base_url: str,
    allowed_hosts: Sequence[str],
    endpoint_path: str,
) -> ApprovedAPIEndpoint:
    """Validate fixed HTTPS base URL, exact host allowlist membership, and fixed path."""
    allowlist = validate_allowed_hosts(allowed_hosts)

    cleaned_base = (base_url or "").strip()
    if not cleaned_base:
        raise SSRFValidationError("MCP_API_BASE_URL must be configured and non-empty.")

    parsed = urlparse(cleaned_base)
    if parsed.scheme.lower() != "https":
        raise SSRFValidationError("MCP_API_BASE_URL must use 'https://' scheme.")
    if parsed.username or parsed.password:
        raise SSRFValidationError("MCP_API_BASE_URL must not contain embedded userinfo credentials.")
    if parsed.query or parsed.fragment:
        raise SSRFValidationError("MCP_API_BASE_URL must not contain query strings or fragments.")
    if not parsed.hostname:
        raise SSRFValidationError("MCP_API_BASE_URL must include a hostname.")

    hostname = parsed.hostname.lower()
    if is_ip_literal(hostname):
        raise SSRFValidationError("MCP_API_BASE_URL must not use an IP literal hostname.")
    if hostname not in allowlist:
        raise SSRFValidationError(f"Hostname '{hostname}' is not in MCP_API_ALLOWED_HOSTS.")

    try:
        port = parsed.port if parsed.port is not None else 443
    except ValueError as exc:
        raise SSRFValidationError("MCP_API_BASE_URL contains an invalid port.") from exc
    if port != 443:
        raise SSRFValidationError("MCP_API_BASE_URL may only target HTTPS port 443.")

    base_path = parsed.path.rstrip("/")
    if ".." in base_path.split("/"):
        raise SSRFValidationError("MCP_API_BASE_URL path must not contain traversal segments.")

    cleaned_path = (endpoint_path or "").strip()
    if not cleaned_path.startswith("/") or any(ch in cleaned_path for ch in ("?", "#", "\\")) or any(
        ch.isspace() for ch in cleaned_path
    ):
        raise SSRFValidationError("MCP_API_ENDPOINT_PATH must be a clean relative path starting with '/'.")
    if ".." in cleaned_path.split("/") or "//" in cleaned_path:
        raise SSRFValidationError("MCP_API_ENDPOINT_PATH must not contain '..' or '//'.")

    full_path = f"{base_path}{cleaned_path}" if base_path else cleaned_path
    return ApprovedAPIEndpoint(
        scheme="https",
        host=hostname,
        port=443,
        path=full_path,
        url=f"https://{hostname}{full_path}",
    )


class _SSRFSafeNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolves DNS once at connect time, validates all IPs, and pins the actual TCP socket."""

    def __init__(
        self,
        *,
        allowed_hosts: frozenset[str],
        resolver: Callable[..., Any] | None = None,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._allowed_hosts = allowed_hosts
        self._resolver = resolver or socket.getaddrinfo
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        normalized_host = host.strip().lower()
        if (
            not normalized_host
            or is_ip_literal(normalized_host)
            or normalized_host not in self._allowed_hosts
        ):
            raise SSRFValidationError(f"Blocked unallowlisted or IP-literal outbound host '{host}'.")
        if int(port) != 443:
            raise SSRFValidationError(f"Blocked non-443 outbound port '{port}'.")

        addrinfo = await asyncio.to_thread(
            self._resolver,
            normalized_host,
            port,
            0,
            socket.SOCK_STREAM,
        )
        if not addrinfo:
            raise SSRFValidationError(f"DNS lookup returned no addresses for '{normalized_host}'.")

        validated_ips: list[str] = []
        for family, _socktype, _proto, _canonname, sockaddr in addrinfo:
            if family not in (socket.AF_INET, socket.AF_INET6) or not sockaddr:
                continue
            validated_ips.append(validate_public_ip(str(sockaddr[0])))

        # Preserve order while deduplicating validated IPs; any private record above fails the request.
        unique_ips = list(dict.fromkeys(validated_ips))
        if not unique_ips:
            raise SSRFValidationError(f"No valid IPv4/IPv6 addresses resolved for '{normalized_host}'.")

        last_exc: Exception | None = None
        for pinned_ip in unique_ips:
            try:
                return await self._inner.connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise SSRFValidationError("Outbound Unix domain socket connections are prohibited.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _CoreAsyncByteStream(httpx.AsyncByteStream):
    """Adapter bridging httpcore response async iterator to httpx.AsyncByteStream."""

    def __init__(self, core_response: httpcore.Response) -> None:
        self._core_response = core_response

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._core_response.aiter_stream():
            yield chunk

    async def aclose(self) -> None:
        await self._core_response.aclose()


class SSRFSafeAsyncTransport(httpx.AsyncBaseTransport):
    """httpx AsyncBaseTransport backed by an SSRF-validating IP-pinning httpcore pool."""

    def __init__(
        self,
        *,
        allowed_hosts: frozenset[str],
        resolver: Callable[..., Any] | None = None,
        inner_backend: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._backend = _SSRFSafeNetworkBackend(
            allowed_hosts=allowed_hosts,
            resolver=resolver,
            inner=inner_backend,
        )
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context or ssl.create_default_context(),
            http1=True,
            http2=False,
            retries=0,
            network_backend=self._backend,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        core_resp = await self._pool.handle_async_request(core_req)
        return httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_CoreAsyncByteStream(core_resp),
            extensions=core_resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _normalize_api_param(value: str | None, field_name: str) -> str | None:
    """Validate and normalize optional string query parameters."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Parameter '{field_name}' must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_PARAM_LENGTH:
        raise ValueError(f"Parameter '{field_name}' exceeds {_MAX_PARAM_LENGTH} characters.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Parameter '{field_name}' contains invalid control characters.")
    return cleaned


def _sanitize_api_error(detail: str, auth_token: SecretStr | None = None) -> str:
    """Scrub bearer tokens or auth credentials from upstream/transport error messages."""
    sanitized = _SENSITIVE_HEADER_RE.sub("Bearer ***REDACTED***", detail)
    if auth_token is not None:
        secret = auth_token.get_secret_value()
        if secret and secret in sanitized:
            sanitized = sanitized.replace(secret, "***REDACTED***")
    return sanitized[:300]


class APIClientExecutor:
    """Executes bounded, SSRF-protected GET requests against a single fixed HTTPS CRM endpoint."""

    def __init__(
        self,
        *,
        endpoint: ApprovedAPIEndpoint,
        allowed_hosts: frozenset[str],
        timeout_seconds: float = 5.0,
        max_response_bytes: int = 131_072,
        auth_token: SecretStr | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: Callable[..., Any] | None = None,
    ) -> None:
        if not 0.5 <= float(timeout_seconds) <= 30.0:
            raise ValueError("timeout_seconds must be between 0.5 and 30.0.")
        if not 1024 <= int(max_response_bytes) <= 262_144:
            raise ValueError("max_response_bytes must be between 1024 and 262144.")

        self.endpoint = endpoint
        self._allowed_hosts = allowed_hosts
        self._timeout_seconds = float(timeout_seconds)
        self._max_response_bytes = int(max_response_bytes)
        self._auth_token = auth_token
        self._transport = transport or SSRFSafeAsyncTransport(
            allowed_hosts=allowed_hosts,
            resolver=dns_resolver,
        )
        self._client: httpx.AsyncClient | None = None

    async def open(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                follow_redirects=False,
                timeout=httpx.Timeout(self._timeout_seconds),
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        else:
            await self._transport.aclose()

    async def get_customer_activity(
        self,
        *,
        customer_name: str | None = None,
        customer_id: str | None = None,
        time_period: str | None = None,
    ) -> dict[str, Any]:
        """Query the fixed approved CRM endpoint and validate typed profile + activity records."""
        if self._client is None:
            await self.open()
        assert self._client is not None

        c_name = _normalize_api_param(customer_name, "customer_name")
        c_id = _normalize_api_param(customer_id, "customer_id")
        period = _normalize_api_param(time_period, "time_period")

        params: dict[str, str] = {}
        if c_name:
            params["customer_name"] = c_name
        if c_id:
            params["customer_id"] = c_id
        if period:
            params["time_period"] = period

        headers: dict[str, str] = {"Accept": "application/json"}
        if self._auth_token is not None:
            secret = self._auth_token.get_secret_value().strip()
            if secret:
                headers["Authorization"] = f"Bearer {secret}"

        try:
            async with self._client.stream(
                "GET",
                self.endpoint.url,
                params=params,
                headers=headers,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise SSRFValidationError(
                        f"HTTP redirects are disabled (received status {response.status_code})."
                    )
                if response.status_code != 200:
                    raise RuntimeError(
                        f"Approved CRM endpoint returned unexpected HTTP {response.status_code}."
                    )

                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > self._max_response_bytes:
                            raise RuntimeError(
                                f"Approved CRM response exceeded {self._max_response_bytes} byte limit."
                            )
                    except ValueError:
                        pass

                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in response.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > self._max_response_bytes:
                        raise RuntimeError(
                            f"Approved CRM response exceeded {self._max_response_bytes} byte limit."
                        )
                    chunks.append(chunk)
                raw_body = b"".join(chunks)
        except SSRFValidationError:
            raise
        except Exception as exc:
            safe_detail = _sanitize_api_error(str(exc), self._auth_token)
            raise RuntimeError(f"CRM API request failed: {type(exc).__name__}: {safe_detail}") from exc

        try:
            decoded = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Approved CRM endpoint returned invalid UTF-8 JSON.") from exc

        try:
            validated = ApprovedAPIResponse.model_validate(decoded)
        except ValidationError as exc:
            raise ValueError("Approved CRM endpoint returned invalid customer activity schema.") from exc

        return {
            "customer": validated.customer.model_dump(mode="json") if validated.customer else None,
            "activities": [item.model_dump(mode="json") for item in validated.activities],
            "count": len(validated.activities),
            "source": f"crm_api:{self.endpoint.host}{self.endpoint.path}",
        }


def create_api_mcp_server(executor: APIClientExecutor) -> MCPServer:
    """Create and configure the read-only `api_server` MCPServer exposing only `api_get_customer_activity`."""

    @asynccontextmanager
    async def _lifespan(_server: MCPServer) -> AsyncIterator[None]:
        await executor.open()
        try:
            yield
        finally:
            await executor.close()

    mcp = MCPServer("api_server", lifespan=_lifespan, log_level="WARNING")

    @mcp.tool()
    async def api_get_customer_activity(
        customer_name: str | None = None,
        customer_id: str | None = None,
        time_period: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve customer profile and recent activities from the approved HTTPS CRM endpoint."""
        return await executor.get_customer_activity(
            customer_name=customer_name,
            customer_id=customer_id,
            time_period=time_period,
        )

    return mcp


def _parse_allowed_hosts_env(raw: str) -> list[str]:
    cleaned = raw.strip()
    if not cleaned:
        return []
    if cleaned.startswith("["):
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            raise SSRFValidationError("MCP_API_ALLOWED_HOSTS JSON must be a list of hostnames.")
        return [str(item) for item in parsed]
    return [part.strip() for part in cleaned.split(",") if part.strip()]


def build_api_executor_from_env() -> APIClientExecutor:
    """Build APIClientExecutor strictly from validated runtime environment variables."""
    allowed_hosts_list = _parse_allowed_hosts_env(os.environ.get("MCP_API_ALLOWED_HOSTS", ""))
    allowed_hosts = validate_allowed_hosts(allowed_hosts_list)
    endpoint = validate_approved_endpoint(
        base_url=os.environ.get("MCP_API_BASE_URL", ""),
        allowed_hosts=list(allowed_hosts),
        endpoint_path=os.environ.get("MCP_API_ENDPOINT_PATH", "/v1/customers/activity"),
    )
    timeout_seconds = float(os.environ.get("MCP_API_TIMEOUT_SECONDS", "5.0"))
    max_response_bytes = int(os.environ.get("MCP_API_MAX_RESPONSE_BYTES", "131072"))
    raw_token = os.environ.get("MCP_API_AUTH_TOKEN", "").strip()
    auth_token = SecretStr(raw_token) if raw_token else None
    return APIClientExecutor(
        endpoint=endpoint,
        allowed_hosts=allowed_hosts,
        timeout_seconds=timeout_seconds,
        max_response_bytes=max_response_bytes,
        auth_token=auth_token,
    )


def main() -> None:
    """Entrypoint for running the read-only REST API MCP server over stdio."""
    from app.utils.logging import configure_mcp_subprocess_logging

    configure_mcp_subprocess_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    executor = build_api_executor_from_env()
    server = create_api_mcp_server(executor)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
