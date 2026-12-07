"""Structured logging configuration with request correlation and secret redaction."""

import contextvars
import json
import logging
import re
import sys
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from pydantic import SecretStr


class _TextScanner(Protocol):
    def scan_text(self, text: str) -> Any: ...


class _TextRedactor(Protocol):
    def redact_text(self, text: str, *, is_synthetic_context: bool = False) -> Any: ...


_LEAF_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
            re.IGNORECASE,
        ),
        False,
    ),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), False),
    (
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
        False,
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), False),
    (re.compile(r"(?i)\bpostgres(?:ql)?://[^:\s/'\"<>]+:[^@\s/'\"<>]+@[^\s'\"<>]+"), False),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{10,}"), False),
    (
        re.compile(
            r"(?i)\b(gemini_api_key|mcp_database_url|neon_admin_database_url|mcp_api_auth_token|"
            r"api_key|apikey|password|passwd|secret_key|access_token|auth_token|client_secret|"
            r"private_key|conninfo|dsn)\b(?:\s*\"|\s*)'?\s*[:=]\s*(?:[\"']([^\"'\r\n]{6,})[\"']|([^\s,;\"'<>]{6,}))"
        ),
        True,
    ),
)
_LEAF_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_LEAF_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_LEAF_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b"
)
_LEAF_SALARY_RE = re.compile(
    r"(?i)\b(salary|compensation|base_pay|annual_pay|annual_salary|hourly_wage|wage)\b"
    r"(\s*[:=]\s*|\s+is\s+)(\$?\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?(?:\s*[kKmM])?)"
)


def _fallback_scrub_text(text: str) -> str:
    """Standalone leaf scrubber active when GuardrailsService redactors are not attached."""
    current = text
    for pattern, is_assignment in _LEAF_SECRET_PATTERNS:
        if is_assignment:
            def _sub_assign(match: re.Match[str]) -> str:
                val = (match.group(2) or match.group(3) or "").strip()
                if not val or val.startswith("[REDACTED_"):
                    return match.group(0)
                return f"{match.group(1)}=[REDACTED_CREDENTIAL]"

            current = pattern.sub(_sub_assign, current)
        else:
            current = pattern.sub("[REDACTED_CREDENTIAL]", current)
    current = _LEAF_SALARY_RE.sub(r"\1\2[REDACTED_SALARY]", current)
    current = _LEAF_SSN_RE.sub("[REDACTED_SSN]", current)
    current = _LEAF_PHONE_RE.sub("[REDACTED_PHONE]", current)
    current = _LEAF_EMAIL_RE.sub("[REDACTED_EMAIL]", current)
    return current

_REQUEST_ID_CTX: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)

_SENSITIVE_FIELD_MARKERS = (
    "api_key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "database_url",
    "connection_string",
    "conninfo",
    "dsn",
    "credential",
    "private_key",
    "cookie",
    "set_cookie",
    "bearer",
)

_MAX_REDACT_DEPTH = 12
_MAX_REDACT_ITEMS = 200
_MAX_CHAINED_EXCEPTIONS = 5
_MAX_SAFE_TEXT_LEN = 4096

_SAFE_TELEMETRY_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "max_output_tokens",
    }
)

_ACTIVE_SECRET_SCANNER: _TextScanner | None = None
_ACTIVE_PII_REDACTOR: _TextRedactor | None = None


def set_log_redactors(
    *,
    secret_scanner: _TextScanner | None = None,
    pii_redactor: _TextRedactor | None = None,
) -> None:
    """Configure runtime secret/PII log redactors sharing GuardrailsService configuration."""
    global _ACTIVE_SECRET_SCANNER, _ACTIVE_PII_REDACTOR  # noqa: PLW0603
    if secret_scanner is not None:
        _ACTIVE_SECRET_SCANNER = secret_scanner
    if pii_redactor is not None:
        _ACTIVE_PII_REDACTOR = pii_redactor


def reset_log_redactors() -> None:
    """Restore standalone leaf secret and PII log scrubbers."""
    global _ACTIVE_SECRET_SCANNER, _ACTIVE_PII_REDACTOR  # noqa: PLW0603
    _ACTIVE_SECRET_SCANNER = None
    _ACTIVE_PII_REDACTOR = None


def sanitize_log_text(text: str) -> str:
    """Scrub secret values, credentials, and personal PII from log or exception strings."""
    if not text:
        return text
    if _ACTIVE_SECRET_SCANNER is None or _ACTIVE_PII_REDACTOR is None:
        return _fallback_scrub_text(text)
    sec = _ACTIVE_SECRET_SCANNER.scan_text(text)
    pii = _ACTIVE_PII_REDACTOR.redact_text(
        sec.redacted_text,
        is_synthetic_context=False,
    )
    return pii.redacted_text

_RESERVED_LOG_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys())


def set_request_id(request_id: str | None) -> contextvars.Token[str | None]:
    """Bind a request ID to the current async execution context."""
    return _REQUEST_ID_CTX.set(request_id)


def reset_request_id(token: contextvars.Token[str | None]) -> None:
    """Restore the previous request ID in the current async execution context."""
    _REQUEST_ID_CTX.reset(token)


def get_request_id() -> str | None:
    """Return the active request ID, if one is bound."""
    return _REQUEST_ID_CTX.get()


def _redact_exception(
    exc: BaseException,
    *,
    _depth: int,
    _seen: set[int],
) -> dict[str, Any]:
    """Build a bounded, scrubbed summary of an exception and its __cause__/__context__ chain."""
    chain: list[dict[str, Any]] = []
    cur: BaseException | None = exc
    seen_exc: set[int] = set()
    for _ in range(_MAX_CHAINED_EXCEPTIONS):
        if cur is None or id(cur) in seen_exc:
            break
        seen_exc.add(id(cur))
        safe_args: list[Any] = []
        for arg in cur.args[:5]:
            if isinstance(arg, str):
                safe_args.append(sanitize_log_text(arg)[:1000])
            elif isinstance(arg, (int, float, bool)) or arg is None:
                safe_args.append(arg)
            else:
                safe_args.append(redact_sensitive(arg, _depth=_depth + 1, _seen=_seen))
        chain.append({"type": type(cur).__name__, "args": safe_args})
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    if len(chain) == 1:
        return chain[0]
    return {"type": type(exc).__name__, "chain": chain}


def redact_sensitive(
    data: Any,
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> Any:
    """Recursively mask sensitive keys and scrub secret/PII strings using safe, bounded types.

    Does not invoke arbitrary object `repr()` or `str()` methods on unknown classes.
    """
    if _depth > _MAX_REDACT_DEPTH:
        return "[MAX_DEPTH]"
    if data is None or isinstance(data, (bool, int, float)):
        return data
    if isinstance(data, SecretStr):
        return "***REDACTED***"
    if isinstance(data, str):
        scrubbed = sanitize_log_text(data)
        return scrubbed[:_MAX_SAFE_TEXT_LEN] if len(scrubbed) > _MAX_SAFE_TEXT_LEN else scrubbed
    if isinstance(data, bytes):
        return f"<bytes:{len(data)}>"
    if isinstance(data, UUID):
        return str(data)
    if isinstance(data, Path):
        return sanitize_log_text(data.as_posix())[:512]
    if isinstance(data, (datetime, date)):
        return data.isoformat()

    seen = set() if _seen is None else _seen

    if isinstance(data, BaseException):
        return _redact_exception(data, _depth=_depth, _seen=seen)

    if isinstance(data, Mapping):
        obj_id = id(data)
        if obj_id in seen:
            return "[CYCLE]"
        seen.add(obj_id)
        try:
            sanitized: dict[str, Any] = {}
            for idx, (key, value) in enumerate(data.items()):
                if idx >= _MAX_REDACT_ITEMS:
                    sanitized["__truncated__"] = True
                    break
                key_str = (
                    sanitize_log_text(key)[:128]
                    if isinstance(key, str)
                    else (
                        str(key)
                        if isinstance(key, (int, float, bool))
                        else f"<{type(key).__name__}>"
                    )
                )
                key_lower = key_str.lower()
                if key_lower in _SAFE_TELEMETRY_KEYS:
                    sanitized[key_str] = redact_sensitive(value, _depth=_depth + 1, _seen=seen)
                elif any(marker in key_lower for marker in _SENSITIVE_FIELD_MARKERS):
                    sanitized[key_str] = "***REDACTED***"
                else:
                    sanitized[key_str] = redact_sensitive(value, _depth=_depth + 1, _seen=seen)
            return sanitized
        finally:
            seen.discard(obj_id)

    if isinstance(data, (list, tuple, set, frozenset)):
        obj_id = id(data)
        if obj_id in seen:
            return "[CYCLE]"
        seen.add(obj_id)
        try:
            items = list(data)
            if isinstance(data, (set, frozenset)):
                items.sort(key=lambda v: (type(v).__name__, str(v) if isinstance(v, (str, int, float, bool)) else ""))
            truncated = items[:_MAX_REDACT_ITEMS]
            return [
                redact_sensitive(item, _depth=_depth + 1, _seen=seen)
                for item in truncated
            ]
        finally:
            seen.discard(obj_id)

    return f"<unserializable:{type(data).__name__}>"


def _safe_json_default(obj: Any) -> Any:
    """Bounded fallback serializer that avoids arbitrary `__repr__`/`__str__` calls."""
    if isinstance(obj, SecretStr):
        return "***REDACTED***"
    if isinstance(obj, BaseException):
        return _redact_exception(obj, _depth=0, _seen=set())
    if isinstance(obj, (set, frozenset)):
        return redact_sensitive(obj)
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Path):
        return sanitize_log_text(obj.as_posix())[:512]
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    return f"<unserializable:{type(obj).__name__}>"


class StructuredJsonFormatter(logging.Formatter):
    """Format log records as single-line JSON objects with secret and PII scrubbing."""

    def format(self, record: logging.LogRecord) -> str:
        raw_message = (
            sanitize_log_text(str(record.msg))
            if not record.args
            else sanitize_log_text(record.getMessage())
        )
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": raw_message[:_MAX_SAFE_TEXT_LEN],
        }

        request_id = get_request_id()
        if request_id:
            payload["request_id"] = request_id

        extras = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _RESERVED_LOG_ATTRS and not key.startswith("_")
        }
        if extras:
            payload["context"] = redact_sensitive(extras)

        if record.exc_info:
            formatted_exc = self.formatException(record.exc_info)
            payload["exception"] = sanitize_log_text(formatted_exc)[:_MAX_SAFE_TEXT_LEN]
        elif record.exc_text:
            payload["exception"] = sanitize_log_text(str(record.exc_text))[:_MAX_SAFE_TEXT_LEN]

        if record.stack_info:
            payload["stack_info"] = sanitize_log_text(str(record.stack_info))[:_MAX_SAFE_TEXT_LEN]

        return json.dumps(payload, default=_safe_json_default)


def configure_logging(log_level: str = "INFO") -> None:
    """Configure root application logging using structured JSON output to stdout."""
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level.upper())

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(StructuredJsonFormatter())

    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    # Keep uvicorn logs aligned without duplicating records.
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(logger_name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True


def configure_mcp_subprocess_logging(log_level: str = "WARNING") -> None:
    """Configure MCP child-process structured JSON logging strictly on sys.stderr.

    stdout is reserved exclusively for MCP stdio JSON-RPC framing and must never receive log text.
    """
    normalized = str(log_level or "WARNING").strip().upper()
    if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        normalized = "WARNING"

    root_logger = logging.getLogger()
    root_logger.setLevel(normalized)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(StructuredJsonFormatter())

    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    for lib_logger_name in ("psycopg", "psycopg.pool", "httpx", "httpcore", "mcp"):
        lib_logger = logging.getLogger(lib_logger_name)
        lib_logger.handlers.clear()
        lib_logger.propagate = True


def get_logger(name: str) -> logging.Logger:
    """Return a named logger."""
    return logging.getLogger(name)
