"""Stage 10B-1 / 10B-2B-1 public-demo abuse protection: Turnstile, per-IP, and global request limiters.

Note on single-instance limits:
    In-memory per-IP buckets, the global rolling 60-second request window, the
    best-effort per-process UTC daily request counter, and Turnstile digest caches
    live strictly inside the single Uvicorn worker's RAM (Render Free tier).
    All counters reset cleanly to zero when the process restarts or Render Free
    spins down after inactivity; the UTC daily counter is a best-effort process
    budget rather than a durable shared quota across restarts or replicas.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
import hashlib
import ipaddress
from ipaddress import IPv4Network, IPv6Network
import math
import time
from typing import Any

from fastapi import HTTPException, Request, status
import httpx

from app.config import Settings
from app.utils.logging import get_logger

_TURNSTILE_HEADER = "x-turnstile-token"
_MAX_TURNSTILE_TOKEN_CHARS = 2048
_REPLAY_TTL_SECONDS = 300.0
_REPLAY_MAX_ENTRIES = 5000
_RATE_LIMIT_MAX_CLIENTS = 10_000
_GLOBAL_WINDOW_SECONDS = 60.0
_VERIFY_CONCURRENCY_ACQUIRE_TIMEOUT = 0.25

_logger = get_logger("app.security.abuse")


def parse_trusted_networks(entries: list[str]) -> tuple[IPv4Network | IPv6Network, ...]:
    """Parse configured CIDR/IP entries into network objects."""
    return tuple(ipaddress.ip_network(entry, strict=False) for entry in entries if entry.strip())


def _normalize_ip_address(raw_value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal and unwrap IPv4-mapped IPv6 addresses to avoid bucket splitting."""
    try:
        parsed = ipaddress.ip_address(raw_value.strip())
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def _is_trusted_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    trusted_networks: tuple[IPv4Network | IPv6Network, ...],
) -> bool:
    for net in trusted_networks:
        if ip_obj.version == net.version and ip_obj in net:
            return True
    return False


def extract_client_ip(
    request: Request,
    trusted_networks: tuple[IPv4Network | IPv6Network, ...],
) -> str:
    """Resolve client IP securely without trusting arbitrary client-supplied headers.

    Forwarding headers are inspected ONLY when the immediate TCP peer belongs to
    `trusted_networks`. Walking `X-Forwarded-For` right-to-left stops cleanly on the
    first malformed entry so corrupted or client-spoofed left hops are never trusted.
    """
    client = request.client
    if client is None or not client.host:
        return "unknown"

    peer_ip = _normalize_ip_address(str(client.host))
    if peer_ip is None:
        return "unknown"

    if not trusted_networks or not _is_trusted_ip(peer_ip, trusted_networks):
        return str(peer_ip)

    raw_xff = request.headers.get("x-forwarded-for", "").strip()
    if raw_xff:
        candidates = [part.strip() for part in raw_xff.split(",") if part.strip()]
        for raw_hop in reversed(candidates):
            hop_ip = _normalize_ip_address(raw_hop)
            if hop_ip is None:
                # Fail closed on malformed forwarding chain instead of walking past corruption.
                return str(peer_ip)
            if not _is_trusted_ip(hop_ip, trusted_networks):
                return str(hop_ip)

    return str(peer_ip)


class InMemoryRateLimiter:
    """Bounded per-process token-bucket rate limiter keyed by client IP."""

    def __init__(
        self,
        *,
        requests_per_minute: int,
        burst: int,
        max_clients: int = _RATE_LIMIT_MAX_CLIENTS,
    ) -> None:
        self._rate_per_second = max(float(requests_per_minute), 1.0) / 60.0
        self._capacity = max(float(burst), 1.0)
        self._max_clients = max(100, int(max_clients))
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def check_limit(self, client_key: str) -> tuple[bool, int]:
        """Consume 1 token for `client_key` or return `(False, retry_after_seconds)`."""
        now = time.monotonic()
        async with self._lock:
            tokens, last_ts = self._buckets.get(client_key, (self._capacity, now))
            elapsed = max(0.0, now - last_ts)
            tokens = min(self._capacity, tokens + elapsed * self._rate_per_second)

            if tokens < 1.0:
                deficit = 1.0 - tokens
                retry_after = max(1, int(math.ceil(deficit / self._rate_per_second)))
                self._buckets[client_key] = (tokens, now)
                self._buckets.move_to_end(client_key)
                return False, retry_after

            tokens -= 1.0
            self._buckets[client_key] = (tokens, now)
            self._buckets.move_to_end(client_key)
            while len(self._buckets) > self._max_clients:
                self._buckets.popitem(last=False)
            return True, 0


class GlobalQuotaLimiter:
    """Keyless per-process rolling 60s request window + best-effort UTC daily budget.

    Stores strictly O(max_rpm) monotonic timestamps and an integer counter (zero prompts,
    emails, PII, or IP addresses). Intended for single-worker Render Free protection;
    counters reset cleanly on process restart or container spin-down.
    """

    def __init__(
        self,
        *,
        max_requests_per_minute: int = 3,
        daily_request_limit: int = 100,
        window_seconds: float = _GLOBAL_WINDOW_SECONDS,
        monotonic_fn: Callable[[], float] = time.monotonic,
        utc_now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._max_rpm = max(1, int(max_requests_per_minute))
        self._daily_limit = max(1, int(daily_request_limit))
        self._window_seconds = max(1.0, float(window_seconds))
        self._monotonic = monotonic_fn
        self._utc_now = utc_now_fn or (lambda: datetime.now(timezone.utc))
        self._window: deque[float] = deque()
        self._utc_day: date = self._utc_now().date()
        self._daily_count = 0
        self._lock = asyncio.Lock()

    async def check_and_consume(self) -> tuple[bool, int]:
        """Consume one global request slot or return `(False, retry_after_seconds)`."""
        now_mono = self._monotonic()
        now_utc = self._utc_now()
        current_day = now_utc.date()

        async with self._lock:
            if current_day != self._utc_day:
                self._utc_day = current_day
                self._daily_count = 0

            cutoff = now_mono - self._window_seconds
            while self._window and self._window[0] <= cutoff:
                self._window.popleft()

            if self._daily_count >= self._daily_limit:
                next_midnight = datetime.combine(
                    current_day + timedelta(days=1),
                    datetime.min.time(),
                    tzinfo=timezone.utc,
                )
                secs = int(math.ceil(max(1.0, (next_midnight - now_utc).total_seconds())))
                return False, min(3600, max(1, secs))

            if len(self._window) >= self._max_rpm:
                wait_seconds = (self._window[0] + self._window_seconds) - now_mono
                retry_after = max(1, int(math.ceil(max(0.001, wait_seconds))))
                return False, retry_after

            self._window.append(now_mono)
            self._daily_count += 1
            return True, 0


class TurnstileVerifier:
    """Fail-closed server-side verifier for Cloudflare Turnstile single-use tokens."""

    def __init__(
        self,
        *,
        secret_key: str,
        siteverify_url: str,
        timeout_seconds: float = 5.0,
        allowed_hostnames: tuple[str, ...] = (),
        expected_action: str | None = None,
        max_concurrent_verifications: int = 8,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._secret_key = secret_key
        self._siteverify_url = siteverify_url
        self._allowed_hostnames = frozenset(h.strip().lower() for h in allowed_hostnames if h.strip())
        self._expected_action = expected_action.strip() if expected_action else None
        self._client = httpx.AsyncClient(
            timeout=timeout_seconds,
            transport=transport,
            follow_redirects=False,
        )
        self._seen_digests: OrderedDict[str, float] = OrderedDict()
        self._in_flight_digests: set[str] = set()
        self._replay_lock = asyncio.Lock()
        self._verify_semaphore = asyncio.Semaphore(max(1, int(max_concurrent_verifications)))

    async def aclose(self) -> None:
        """Close the underlying async HTTP client cleanly."""
        await self._client.aclose()

    def _prune_replay_cache(self, now: float) -> None:
        cutoff = now - _REPLAY_TTL_SECONDS
        while self._seen_digests:
            _, ts = next(iter(self._seen_digests.items()))
            if ts >= cutoff and len(self._seen_digests) <= _REPLAY_MAX_ENTRIES:
                break
            self._seen_digests.popitem(last=False)

    async def preflight_token(self, token: str | None) -> tuple[str, str]:
        """Validate token shape and check single-use replay cache locally before Siteverify HTTP."""
        cleaned = (token or "").strip()
        if not cleaned or len(cleaned) > _MAX_TURNSTILE_TOKEN_CHARS:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bot verification challenge failed or missing.",
            )

        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        now = time.monotonic()
        async with self._replay_lock:
            self._prune_replay_cache(now)
            if digest in self._seen_digests:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Bot verification token already used. Please refresh the challenge.",
                )
        return cleaned, digest

    async def verify_token(self, token: str | None, *, client_ip: str | None = None) -> None:
        """Validate a Turnstile token via bounded Siteverify call; fail closed on any error."""
        cleaned, digest = await self.preflight_token(token)

        async with self._replay_lock:
            if digest in self._in_flight_digests or digest in self._seen_digests:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Bot verification token already used. Please refresh the challenge.",
                )
            self._in_flight_digests.add(digest)

        try:
            payload: dict[str, Any] = {
                "secret": self._secret_key,
                "response": cleaned,
            }
            if client_ip and client_ip != "unknown":
                payload["remoteip"] = client_ip

            try:
                await asyncio.wait_for(
                    self._verify_semaphore.acquire(),
                    timeout=_VERIFY_CONCURRENCY_ACQUIRE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                _logger.warning("Turnstile verification concurrency limit reached")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Verification service is temporarily busy. Please retry shortly.",
                    headers={"Retry-After": "2"},
                ) from None

            try:
                try:
                    response = await self._client.post(self._siteverify_url, json=payload)
                except httpx.HTTPError as exc:
                    _logger.warning(
                        "Turnstile verification request failed",
                        extra={"error": type(exc).__name__},
                    )
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="Verification service is temporarily unavailable. Please retry shortly.",
                    ) from None
            finally:
                self._verify_semaphore.release()

            if response.status_code != status.HTTP_200_OK:
                _logger.warning(
                    "Turnstile verification returned non-200 status",
                    extra={"status_code": response.status_code},
                )
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Verification service is temporarily unavailable. Please retry shortly.",
                )

            try:
                data = response.json()
            except ValueError:
                _logger.warning("Turnstile verification returned non-JSON payload")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Verification service is temporarily unavailable. Please retry shortly.",
                ) from None

            if not isinstance(data, dict) or data.get("success") is not True:
                raw_codes = data.get("error-codes") if isinstance(data, dict) else None
                safe_codes = (
                    [str(code)[:64] for code in raw_codes[:5]]
                    if isinstance(raw_codes, list)
                    else []
                )
                _logger.warning(
                    "Turnstile challenge rejected",
                    extra={"error_codes": safe_codes},
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Bot verification challenge failed.",
                )

            if self._allowed_hostnames:
                resp_host = str(data.get("hostname") or "").strip().lower()
                if resp_host not in self._allowed_hostnames:
                    _logger.warning("Turnstile hostname mismatch")
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Bot verification hostname mismatch.",
                    )

            if self._expected_action:
                resp_action = str(data.get("action") or "").strip()
                if resp_action != self._expected_action:
                    _logger.warning("Turnstile action mismatch")
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Bot verification action mismatch.",
                    )

            async with self._replay_lock:
                self._prune_replay_cache(time.monotonic())
                self._seen_digests[digest] = time.monotonic()
                self._seen_digests.move_to_end(digest)
        finally:
            async with self._replay_lock:
                self._in_flight_digests.discard(digest)


def _get_or_init_turnstile_verifier(request: Request, settings: Settings) -> TurnstileVerifier:
    verifier: TurnstileVerifier | None = getattr(request.app.state, "turnstile_verifier", None)
    if verifier is None:
        if settings.turnstile_secret_key is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Bot verification service is not configured.",
            )
        transport = getattr(request.app.state, "turnstile_http_transport", None)
        verifier = TurnstileVerifier(
            secret_key=settings.turnstile_secret_key.get_secret_value(),
            siteverify_url=settings.turnstile_siteverify_url,
            timeout_seconds=settings.turnstile_timeout_seconds,
            allowed_hostnames=tuple(settings.turnstile_allowed_hostnames),
            expected_action=settings.turnstile_expected_action,
            max_concurrent_verifications=settings.turnstile_max_concurrent_verifications,
            transport=transport,
        )
        request.app.state.turnstile_verifier = verifier
    return verifier


async def enforce_rate_limit_only(request: Request, settings: Settings) -> None:
    """Enforce per-IP rate limiting on secondary API endpoints without Turnstile re-challenge."""
    if not settings.rate_limit_enabled:
        return
    trusted_networks = getattr(request.app.state, "trusted_proxy_networks", None)
    if trusted_networks is None:
        trusted_networks = parse_trusted_networks(settings.trusted_proxy_ips)
    client_ip = extract_client_ip(request, trusted_networks)
    limiter: InMemoryRateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        limiter = InMemoryRateLimiter(
            requests_per_minute=settings.rate_limit_requests_per_minute,
            burst=settings.rate_limit_burst,
        )
        request.app.state.rate_limiter = limiter
    allowed, retry_after = await limiter.check_limit(client_ip)
    if not allowed:
        _logger.warning(
            "Public API rate limit exceeded",
            extra={"path": request.url.path, "retry_after_seconds": retry_after},
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Please retry shortly.",
            headers={"Retry-After": str(retry_after)},
        )


async def enforce_public_abuse_protection(request: Request, settings: Settings) -> None:
    """Enforce Turnstile preflight, pre-verification per-IP limiter, Turnstile, and global rolling limit."""
    if (
        not settings.turnstile_enabled
        and not settings.rate_limit_enabled
        and not settings.global_rate_limit_enabled
    ):
        return

    trusted_networks = getattr(request.app.state, "trusted_proxy_networks", None)
    if trusted_networks is None:
        trusted_networks = parse_trusted_networks(settings.trusted_proxy_ips)
    client_ip = extract_client_ip(request, trusted_networks)

    verifier: TurnstileVerifier | None = None
    turnstile_token: str | None = None
    if settings.turnstile_enabled:
        verifier = _get_or_init_turnstile_verifier(request, settings)
        turnstile_token = request.headers.get(_TURNSTILE_HEADER)
        # Reject missing, malformed, or replayed tokens with HTTP 403 before consuming quotas or calling Siteverify.
        await verifier.preflight_token(turnstile_token)

    if settings.rate_limit_enabled:
        limiter: InMemoryRateLimiter | None = getattr(request.app.state, "rate_limiter", None)
        if limiter is None:
            limiter = InMemoryRateLimiter(
                requests_per_minute=settings.rate_limit_requests_per_minute,
                burst=settings.rate_limit_burst,
            )
            request.app.state.rate_limiter = limiter
        allowed, retry_after = await limiter.check_limit(client_ip)
        if not allowed:
            _logger.warning(
                "Public API rate limit exceeded",
                extra={"path": request.url.path, "retry_after_seconds": retry_after},
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Please retry shortly.",
                headers={"Retry-After": str(retry_after)},
            )

    if verifier is not None:
        await verifier.verify_token(turnstile_token, client_ip=client_ip)

    if settings.global_rate_limit_enabled:
        global_limiter: GlobalQuotaLimiter | None = getattr(
            request.app.state,
            "global_rate_limiter",
            None,
        )
        if global_limiter is None:
            global_limiter = GlobalQuotaLimiter(
                max_requests_per_minute=settings.global_rate_limit_rpm,
                daily_request_limit=settings.global_daily_request_limit,
            )
            request.app.state.global_rate_limiter = global_limiter
        allowed, retry_after = await global_limiter.check_and_consume()
        if not allowed:
            _logger.warning(
                "Global request budget exceeded",
                extra={"path": request.url.path, "retry_after_seconds": retry_after},
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Service request limit reached. Please retry shortly.",
                headers={"Retry-After": str(retry_after)},
            )
