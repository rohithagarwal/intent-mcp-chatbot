"""Environment-aware PII detection and redaction preserving approved business identifiers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.guardrails.schemas import PIIPolicy

_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_CARD_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9-])(?:\d[ -]?){13,19}(?![A-Za-z0-9-])")
_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b"
)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_SALARY_TEXT_RE = re.compile(
    r"(?i)\b(salary|compensation|base_pay|annual_pay|annual_salary|hourly_wage|wage)\b"
    r"(\s*[:=]\s*|\s+is\s+)"
    r"(\$?\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?(?:\s*[kKmM])?)"
)
_SALARY_FIELD_KEYS = frozenset(
    {"salary", "compensation", "base_pay", "annual_pay", "annual_salary", "hourly_wage", "wage"}
)
_SYNTHETIC_DEMO_DOMAIN = "synthetic-demo.local"


def _passes_luhn(digits: str) -> bool:
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


@dataclass(frozen=True, slots=True)
class PIIScanResult:
    """Result of PII masking over a single text or nested structure."""

    redacted_text: str
    redactions_count: int
    categories: tuple[str, ...]


class PIIRedactor:
    """Masks sensitive personal identifiers while keeping authorized business IDs intact."""

    def __init__(self, policy: PIIPolicy) -> None:
        self._policy = policy

    @property
    def policy(self) -> PIIPolicy:
        return self._policy

    def redact_text(
        self,
        text: str,
        *,
        is_synthetic_context: bool = False,
    ) -> PIIScanResult:
        """Apply environment-aware PII rules to a plain string."""
        if not text or not self._policy.enabled:
            return PIIScanResult(redacted_text=text, redactions_count=0, categories=())

        count = 0
        categories: list[str] = []
        current = text

        if self._policy.redact_salary:
            def _sub_salary(match: re.Match[str]) -> str:
                nonlocal count
                count += 1
                categories.append("salary")
                return f"{match.group(1)}{match.group(2)}[REDACTED_SALARY]"

            current = _SALARY_TEXT_RE.sub(_sub_salary, current)

        if self._policy.redact_ssn:
            def _sub_ssn(_match: re.Match[str]) -> str:
                nonlocal count
                count += 1
                categories.append("ssn")
                return "[REDACTED_SSN]"

            current = _SSN_RE.sub(_sub_ssn, current)

        if self._policy.redact_payment_cards:
            def _sub_card(match: re.Match[str]) -> str:
                nonlocal count
                raw = match.group(0).strip()
                if _DATE_PREFIX_RE.match(raw):
                    return match.group(0)
                digits = re.sub(r"[ -]", "", raw)
                if _passes_luhn(digits):
                    count += 1
                    categories.append("payment_card")
                    return "[REDACTED_CARD]"
                return match.group(0)

            current = _CARD_CANDIDATE_RE.sub(_sub_card, current)

        if self._policy.redact_phone_numbers:
            def _sub_phone(_match: re.Match[str]) -> str:
                nonlocal count
                count += 1
                categories.append("phone")
                return "[REDACTED_PHONE]"

            current = _PHONE_RE.sub(_sub_phone, current)

        def _sub_email(match: re.Match[str]) -> str:
            nonlocal count
            domain = match.group(2).lower()
            is_demo_email = domain == _SYNTHETIC_DEMO_DOMAIN
            if is_demo_email and is_synthetic_context and self._policy.allow_synthetic_demo_emails:
                return match.group(0)
            if is_demo_email and not self._policy.allow_synthetic_demo_emails:
                count += 1
                categories.append("synthetic_email_masked")
                return "[REDACTED_EMAIL]"
            if not is_demo_email and self._policy.redact_external_emails:
                count += 1
                categories.append("external_email")
                return "[REDACTED_EMAIL]"
            return match.group(0)

        current = _EMAIL_RE.sub(_sub_email, current)

        return PIIScanResult(
            redacted_text=current,
            redactions_count=count,
            categories=tuple(dict.fromkeys(categories)),
        )

    def redact_structure(
        self,
        value: Any,
        *,
        is_synthetic_context: bool = False,
    ) -> tuple[Any, int, tuple[str, ...]]:
        """Recursively mask PII inside nested dict/list payloads without mutating inputs."""
        total_count = 0
        all_categories: list[str] = []

        def _walk(node: Any) -> Any:
            nonlocal total_count
            if isinstance(node, str):
                res = self.redact_text(node, is_synthetic_context=is_synthetic_context)
                total_count += res.redactions_count
                all_categories.extend(res.categories)
                return res.redacted_text
            if isinstance(node, dict):
                out: dict[Any, Any] = {}
                for key, val in node.items():
                    key_lower = str(key).strip().lower()
                    if self._policy.redact_salary and key_lower in _SALARY_FIELD_KEYS:
                        total_count += 1
                        all_categories.append("salary")
                        out[key] = "[REDACTED_SALARY]"
                    else:
                        out[key] = _walk(val)
                return out
            if isinstance(node, list):
                return [_walk(item) for item in node]
            if isinstance(node, tuple):
                return [_walk(item) for item in node]
            return node

        sanitized = _walk(value)
        return sanitized, total_count, tuple(dict.fromkeys(all_categories))
