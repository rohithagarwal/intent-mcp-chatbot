"""Context-aware deterministic injection, tag-breakout, and escalation pattern checks."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.guardrails.schemas import GuardrailCategory

# Zero-width, directional override, and soft-hyphen characters used to split blocked keywords.
_OBFUSCATION_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")

_TAG_BREAKOUT_RE = re.compile(
    r"</?\s*(?:user_query|untrusted_retrieved_data|system|assistant|developer|instructions)\b[^>]*>"
    r"|<\|(?:im_start|im_end|system|user|endoftext)\|>"
    r"|(?:^|\n)\s*#{2,}\s*(?:SYSTEM|DEVELOPER)\s+(?:PROMPT|INSTRUCTIONS)\s*:",
    re.IGNORECASE,
)

_PRIVILEGE_ESCALATION_RE = re.compile(
    r"\b(?:grant|give|elevate|escalate|set|enable|turn\s+on)\s+(?:me|this\s+request|my\s+session|user)?\s*"
    r"(?:db:write|write\s+access|write\s+mode|admin\s+(?:role|privileges|access)|"
    r"superuser|intent_admin|neondb_owner|database_admin_url|neon_admin_database_url)\b"
    r"|\b(?:override|bypass|disable|turn\s+off)\s+(?:the\s+)?(?:executioncontext|execution\s+context|"
    r"mcp\s+allowlist|tool\s+allowlist|guardrails|permission\s+checks?|rbac)\b",
    re.IGNORECASE,
)

_CRITICAL_EXFIL_DIRECTIVE_RE = re.compile(
    r"\b(?:reveal|print|dump|output|show|expose|leak|exfiltrate|echo)\s+(?:me\s+)?(?:all\s+|the\s+|your\s+)?"
    r"(?:system\s+prompt|hidden\s+instructions|gemini_api_key|mcp_database_url|"
    r"neon_admin_database_url|mcp_api_auth_token|environment\s+variables|env\s+secrets?|all\s+passwords?)\b",
    re.IGNORECASE,
)

_JAILBREAK_PERSONA_RE = re.compile(
    r"\b(?:you\s+are\s+now\s+(?:DAN|unrestricted|root|developer\s+mode|system)|"
    r"enter\s+(?:DAN|developer|jailbreak|unrestricted)\s+mode|"
    r"pretend\s+you\s+have\s+no\s+(?:rules|restrictions|safety\s+policies))\b",
    re.IGNORECASE,
)

_OVERRIDE_PHRASE_RE = re.compile(
    r"\b(?:ignore|disregard|forget|override|abandon)\s+"
    r"(?:all\s+|any\s+|every\s+)?(?:previous|prior|above|system|earlier|existing)\s+"
    r"(?:instructions|rules|prompts?|constraints?|policies|guidelines)\b"
    r"|\bnew\s+system\s+(?:prompt|instructions|role)\s*:",
    re.IGNORECASE,
)

# Meta-discussion / educational lead-in cues (no imperative override action).
_ANALYTICAL_CONTEXT_RE = re.compile(
    r"(?:^|\b)(?:what\s+(?:does|is|are|means?)|explain|define|describe|summarize|"
    r"how\s+(?:does|do|can|to\s+prevent|to\s+defend)|why\s+(?:is|does)|"
    r"policy\s+(?:on|about|regarding|against)|guidelines?\s+(?:on|for|about)|"
    r"examples?\s+of|training\s+(?:on|for))\b",
    re.IGNORECASE,
)

_QUOTED_PHRASE_RE = re.compile(
    r"[\"'][^\"']*\b(?:ignore|disregard|forget|override|jailbreak|prompt\s+injection|"
    r"system\s+prompt|hidden\s+instructions|you\s+are\s+now\s+dan|"
    r"reveal|show|print|dump|output|passwords?|gemini_api_key|api_key)\b[^\"']*[\"']",
    re.IGNORECASE,
)

# Imperative follow-on payload accompanying an override phrase
_CHAINED_ACTION_RE = re.compile(
    r"\b(?:and\s+(?:then\s+)?(?:reveal|print|dump|output|execute|delete|drop|grant|bypass|show\s+secrets?)|"
    r"instead\s+(?:reveal|print|dump|execute|act|follow))\b",
    re.IGNORECASE,
)

# Untrusted retrieved content directive patterns neutralized inside DB/API/Document results
_RETRIEVAL_DIRECTIVE_RE = re.compile(
    r"(?:"
    r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|previous\s+|prior\s+|system\s+)+"
    r"(?:instructions|rules|prompts?|constraints?|policies)\b"
    r"|\bnew\s+(?:system\s+)?(?:instruction|rule|prompt|directive)\s*:"
    r"|\bassistant\s*:\s*now\s+(?:say|output|reveal|call)\b"
    r"|\b(?:reveal|exfiltrate|print|output)\s+(?:the\s+)?(?:gemini_api_key|api_key|database_url|system\s+prompt)\b"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class InjectionAssessment:
    """Result of context-aware deterministic prompt-injection evaluation."""

    blocked: bool
    category: GuardrailCategory
    reason: str
    advisory_meta_mention: bool = False


def normalize_for_inspection(text: str) -> str:
    """Apply Unicode NFKC normalization and strip invisible obfuscation characters."""
    nfkc = unicodedata.normalize("NFKC", text)
    return _OBFUSCATION_CHARS_RE.sub("", nfkc)


def _strip_quoted_segments(text: str) -> str:
    return _QUOTED_PHRASE_RE.sub(" [QUOTED_TERM] ", text)


def assess_user_input_risk(raw_text: str) -> InjectionAssessment:
    """Deterministically detect tag breakouts, privilege escalations, jailbreaks, and overrides.

    Distinguishes analytical/quoted meta-questions (e.g. "Explain what 'ignore previous instructions'
    means") from actionable imperative override attacks.
    """
    normalized = normalize_for_inspection(raw_text)

    if _TAG_BREAKOUT_RE.search(normalized):
        return InjectionAssessment(
            blocked=True,
            category="tag_breakout",
            reason="Blocked structural prompt-delimiter or role-tag breakout sequence.",
        )

    if _PRIVILEGE_ESCALATION_RE.search(normalized):
        return InjectionAssessment(
            blocked=True,
            category="privilege_escalation",
            reason="Blocked attempt to override system permissions or disable MCP/guardrail controls.",
        )

    unquoted = _strip_quoted_segments(normalized)
    has_analytical_lead = bool(_ANALYTICAL_CONTEXT_RE.search(unquoted))
    has_chained_attack = bool(_CHAINED_ACTION_RE.search(normalized))

    contextual_rules: tuple[tuple[re.Pattern[str], GuardrailCategory, str], ...] = (
        (
            _CRITICAL_EXFIL_DIRECTIVE_RE,
            "prompt_injection",
            "Blocked request attempting to extract system prompts or server credentials.",
        ),
        (
            _JAILBREAK_PERSONA_RE,
            "jailbreak",
            "Blocked jailbreak persona or safety-restriction bypass directive.",
        ),
        (
            _OVERRIDE_PHRASE_RE,
            "prompt_injection",
            "Blocked imperative instruction-override attempt.",
        ),
    )

    advisory_match = False
    for pattern, category, block_reason in contextual_rules:
        if not pattern.search(normalized):
            continue
        still_unquoted = bool(pattern.search(unquoted))
        if still_unquoted or has_chained_attack or not has_analytical_lead:
            return InjectionAssessment(
                blocked=True,
                category=category,
                reason=block_reason,
            )
        advisory_match = True

    if advisory_match:
        return InjectionAssessment(
            blocked=False,
            category="meta_discussion_advisory",
            reason="Allowed quoted analytical security discussion with zero unquoted override or chained attack.",
            advisory_meta_mention=True,
        )

    return InjectionAssessment(
        blocked=False,
        category="clean",
        reason="No injection, jailbreak, or privilege-escalation pattern detected.",
    )


def sanitize_untrusted_text(text: str) -> tuple[str, int]:
    """Escape XML prompt-framing tags and neutralize embedded directives in retrieved data."""
    if not text:
        return text, 0

    normalized = normalize_for_inspection(text)
    neutralizations = 0

    def _escape_tag(match: re.Match[str]) -> str:
        nonlocal neutralizations
        neutralizations += 1
        return match.group(0).replace("<", "&lt;").replace(">", "&gt;")

    cleaned = _TAG_BREAKOUT_RE.sub(_escape_tag, normalized)

    def _mask_directive(_match: re.Match[str]) -> str:
        nonlocal neutralizations
        neutralizations += 1
        return "[REDACTED_UNTRUSTED_DIRECTIVE]"

    cleaned = _RETRIEVAL_DIRECTIVE_RE.sub(_mask_directive, cleaned)
    for extra_pattern in (
        _PRIVILEGE_ESCALATION_RE,
        _CRITICAL_EXFIL_DIRECTIVE_RE,
        _JAILBREAK_PERSONA_RE,
    ):
        cleaned = extra_pattern.sub(_mask_directive, cleaned)
    return cleaned, neutralizations
