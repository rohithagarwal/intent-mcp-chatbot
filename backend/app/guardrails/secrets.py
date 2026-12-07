"""Secret and credential scanning using structural signatures and bounded HMAC-SHA256 fragments."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.guardrails.patterns import normalize_for_inspection

_REDACTED_TOKEN = "[REDACTED_CREDENTIAL]"
_SLIDING_WINDOW = 10
_MIN_FULL_SECRET_LEN = 8
_MIN_SLIDING_SECRET_LEN = 12
_JSON_DELIM_STRIP = "\"'{}[],;"
_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "gemini_api_key",
        "mcp_database_url",
        "neon_admin_database_url",
        "mcp_api_auth_token",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "secret_key",
        "access_token",
        "auth_token",
        "client_secret",
        "private_key",
    }
)

_STRUCTURAL_SECRET_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    (
        "pem_private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
            re.IGNORECASE,
        ),
        True,
    ),
    (
        "gemini_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        True,
    ),
    (
        "provider_api_key",
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
        True,
    ),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        True,
    ),
    (
        "postgres_credential_uri",
        re.compile(r"(?i)\bpostgres(?:ql)?://[^:\s/'\"<>]+:[^@\s/'\"<>]+@[^\s'\"<>]+"),
        True,
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{10,}"),
        True,
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(gemini_api_key|mcp_database_url|neon_admin_database_url|mcp_api_auth_token|"
            r"api_key|apikey|password|passwd|secret_key|access_token|auth_token|client_secret|"
            r"private_key)\b(?:\s*\"|\s*)'?\s*[:=]\s*"
            r"(?:[\"']([^\"'\r\n]{6,})[\"']|([^\s,;\"'<>]{6,}))"
        ),
        True,
    ),
)

_TOKEN_EXTRACT_RE = re.compile(r"\S+")


@dataclass(frozen=True, slots=True)
class SecretScanResult:
    """Normalized outcome of scanning a text value for credentials and secret fragments."""

    has_secret: bool
    critical_secret: bool
    categories: tuple[str, ...]
    redacted_text: str
    findings_count: int


class SecretFingerprinter:
    """Computes ephemeral HMAC-SHA256 digests for full and bounded exact fragments of configured secrets.

    Important design properties:
    - Uses a per-process random 32-byte HMAC key so digests cannot be precomputed offline.
    - Stores ONLY HMAC-SHA256 digests, never plaintext secrets in attributes.
    - Supports bounded exact-fragment detection (>= 10-char sliding windows and >= 8-char
      full/prefix/suffix exact matches). Transformed variants (Base64/hex/split < 8 chars
      across distinct JSON keys) are NOT guaranteed to match fingerprints.
    - Pure Python immutable `str` objects in Settings/OS memory cannot be zeroed from RAM.
    """

    def __init__(self, raw_secrets: list[str] | tuple[str, ...] = ()) -> None:
        self._hmac_key = os.urandom(32)
        self._full_digests: frozenset[bytes] = frozenset()
        self._window_digests: frozenset[bytes] = frozenset()
        self._short_edge_digests: frozenset[bytes] = frozenset()

        full_set: set[bytes] = set()
        window_set: set[bytes] = set()
        edge_set: set[bytes] = set()

        for raw in raw_secrets:
            for candidate in self._expand_secret_variants(raw):
                if len(candidate) >= _MIN_FULL_SECRET_LEN:
                    full_set.add(self._digest(candidate))
                if len(candidate) >= 10:
                    edge_set.add(self._digest(candidate[:8]))
                    edge_set.add(self._digest(candidate[-8:]))
                if len(candidate) >= _MIN_SLIDING_SECRET_LEN:
                    for idx in range(len(candidate) - _SLIDING_WINDOW + 1):
                        window_set.add(self._digest(candidate[idx : idx + _SLIDING_WINDOW]))

        self._full_digests = frozenset(full_set)
        self._window_digests = frozenset(window_set)
        self._short_edge_digests = frozenset(edge_set)

    @property
    def has_registered_secrets(self) -> bool:
        return bool(self._full_digests or self._window_digests or self._short_edge_digests)

    def _digest(self, text: str) -> bytes:
        return hmac.new(self._hmac_key, text.encode("utf-8"), hashlib.sha256).digest()

    @staticmethod
    def _expand_secret_variants(raw: str) -> list[str]:
        cleaned = raw.strip()
        if not cleaned:
            return []
        variants = [cleaned]
        parsed = urlparse(cleaned)
        if parsed.password:
            variants.append(parsed.password)
        return list(dict.fromkeys(variants))

    def scan_and_redact(self, text: str) -> tuple[bool, list[str], str]:
        """Detect configured secret matches in raw, punctuation-stripped, and newline-collapsed text."""
        if not text or not self.has_registered_secrets:
            return False, [], text

        matched_categories: list[str] = []
        redacted = text

        # 1. Check raw whitespace tokens and JSON-punctuation-stripped inner tokens.
        for match in _TOKEN_EXTRACT_RE.finditer(text):
            raw_token = match.group(0)
            candidates = {raw_token, raw_token.strip(_JSON_DELIM_STRIP)}
            # Also extract embedded segments if wrapped in key=val or JSON escaped quotes
            for sub in list(candidates):
                for part in re.split(r"[\"'\\]", sub):
                    if len(part) >= _MIN_FULL_SECRET_LEN:
                        candidates.add(part)
                if "=" in sub:
                    _, _, rhs = sub.partition("=")
                    rhs_clean = rhs.strip(_JSON_DELIM_STRIP)
                    if len(rhs_clean) >= _MIN_FULL_SECRET_LEN:
                        candidates.add(rhs_clean)

            token_hit = False
            for token in candidates:
                if len(token) < _MIN_FULL_SECRET_LEN:
                    continue
                if self._matches_any_digest(token):
                    token_hit = True
                    break

            if token_hit:
                matched_categories.append("configured_secret_fragment")
                redacted = redacted.replace(raw_token, _REDACTED_TOKEN)

        # 2. Check newline/whitespace-collapsed span for secrets wrapped across line breaks.
        if "\n" in text or "\r" in text:
            collapsed = re.sub(r"[\r\n]+\s*", "", text)
            if collapsed != text:
                for token in _TOKEN_EXTRACT_RE.findall(collapsed):
                    cleaned = token.strip(_JSON_DELIM_STRIP)
                    if len(cleaned) >= _MIN_FULL_SECRET_LEN and self._matches_any_digest(cleaned):
                        matched_categories.append("configured_secret_newline_wrapped")
                        # Redact whole text fail-safely when a multiline secret spans lines
                        return True, list(dict.fromkeys(matched_categories)), _REDACTED_TOKEN

        if matched_categories:
            return True, list(dict.fromkeys(matched_categories)), redacted
        return False, [], text

    def _matches_any_digest(self, candidate: str) -> bool:
        if len(candidate) >= _MIN_FULL_SECRET_LEN and self._digest(candidate) in self._full_digests:
            return True
        if len(candidate) == 8 and self._digest(candidate) in self._short_edge_digests:
            return True
        if len(candidate) >= _SLIDING_WINDOW and self._window_digests:
            for idx in range(len(candidate) - _SLIDING_WINDOW + 1):
                if self._digest(candidate[idx : idx + _SLIDING_WINDOW]) in self._window_digests:
                    return True
        if len(candidate) >= 10 and self._short_edge_digests:
            for idx in range(len(candidate) - 8 + 1):
                if self._digest(candidate[idx : idx + 8]) in self._short_edge_digests:
                    return True
        return False


class SecretScanner:
    """Combines structural secret patterns with SecretFingerprinter across all pipeline inputs/outputs."""

    def __init__(self, fingerprinter: SecretFingerprinter | None = None) -> None:
        self._fingerprinter = fingerprinter or SecretFingerprinter()

    def scan_text(self, text: str) -> SecretScanResult:
        """Inspect text for structural secrets and configured secret fragments."""
        if not text:
            return SecretScanResult(
                has_secret=False,
                critical_secret=False,
                categories=(),
                redacted_text=text,
                findings_count=0,
            )

        categories: list[str] = []
        critical = False
        findings = 0
        current = normalize_for_inspection(text)

        for label, pattern, is_critical in _STRUCTURAL_SECRET_RULES:
            def _replace(match: re.Match[str], _label: str = label) -> str:
                nonlocal findings, critical
                if _label == "credential_assignment":
                    assigned = (match.group(2) or match.group(3) or "").strip()
                    if not assigned or assigned.startswith("[REDACTED_"):
                        return match.group(0)
                    findings += 1
                    if is_critical:
                        critical = True
                    categories.append(_label)
                    return f"{match.group(1)}={_REDACTED_TOKEN}"
                findings += 1
                if is_critical:
                    critical = True
                categories.append(_label)
                return _REDACTED_TOKEN

            current = pattern.sub(_replace, current)

        fp_hit, fp_cats, fp_redacted = self._fingerprinter.scan_and_redact(current)
        if fp_hit:
            critical = True
            findings += len(fp_cats)
            categories.extend(fp_cats)
            current = fp_redacted

        unique_cats = tuple(dict.fromkeys(categories))
        return SecretScanResult(
            has_secret=findings > 0,
            critical_secret=critical,
            categories=unique_cats,
            redacted_text=current,
            findings_count=findings,
        )

    def scan_structure(self, value: Any) -> tuple[Any, SecretScanResult]:
        """Recursively scan nested dict/list/string structures without mutating inputs."""
        all_cats: list[str] = []
        total_findings = 0
        any_critical = False

        def _walk(node: Any) -> Any:
            nonlocal total_findings, any_critical
            if isinstance(node, str):
                res = self.scan_text(node)
                if res.has_secret:
                    total_findings += res.findings_count
                    any_critical = any_critical or res.critical_secret
                    all_cats.extend(res.categories)
                return res.redacted_text
            if isinstance(node, dict):
                sanitized_dict: dict[Any, Any] = {}
                for k, v in node.items():
                    clean_k = _walk(k) if isinstance(k, str) else k
                    if (
                        isinstance(clean_k, str)
                        and clean_k.strip().lower() in _SENSITIVE_FIELD_NAMES
                        and isinstance(v, str)
                        and len(v.strip()) >= 6
                        and not v.strip().startswith("[REDACTED_")
                    ):
                        total_findings += 1
                        any_critical = True
                        all_cats.append("structured_credential_field")
                        sanitized_dict[clean_k] = _REDACTED_TOKEN
                    else:
                        sanitized_dict[clean_k] = _walk(v)
                return sanitized_dict
            if isinstance(node, list):
                return [_walk(item) for item in node]
            if isinstance(node, tuple):
                return [_walk(item) for item in node]
            return node

        sanitized = _walk(value)
        combined = SecretScanResult(
            has_secret=total_findings > 0,
            critical_secret=any_critical,
            categories=tuple(dict.fromkeys(all_cats)),
            redacted_text="",
            findings_count=total_findings,
        )
        return sanitized, combined
