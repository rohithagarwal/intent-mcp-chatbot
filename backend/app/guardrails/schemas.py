"""Typed contracts, policies, and audit records for Phase 6 GuardrailsService."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.skills.schemas import SkillResult

GuardrailAction = Literal["allow", "sanitize", "fallback", "block"]
GuardrailStage = Literal["input", "retrieval_step", "retrieval_bundle", "output", "fallback"]
GuardrailCategory = Literal[
    "clean",
    "prompt_injection",
    "jailbreak",
    "privilege_escalation",
    "tag_breakout",
    "indirect_injection",
    "secret_leakage",
    "pii_redaction",
    "grounding_violation",
    "partial_execution_mismatch",
    "malformed_output",
    "payload_size_limit",
    "guardrail_internal_error",
    "meta_discussion_advisory",
]


class PIIPolicy(BaseModel):
    """Environment-aware PII detection and masking configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    allow_synthetic_demo_emails: bool = False
    redact_external_emails: bool = True
    redact_phone_numbers: bool = True
    redact_ssn: bool = True
    redact_payment_cards: bool = True
    redact_salary: bool = True


class GuardrailCheckRecord(BaseModel):
    """Audit record describing a single guardrail evaluation checkpoint."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: GuardrailStage
    action: GuardrailAction
    category: GuardrailCategory
    reason: str = Field(min_length=1, max_length=300)
    redactions_count: int = Field(default=0, ge=0)


class GuardrailSummary(BaseModel):
    """Compact summary attached to traces for observability without exposing sensitive data."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    final_action: GuardrailAction = "allow"
    blocked_stage: GuardrailStage | None = None
    blocked_category: GuardrailCategory | None = None
    pii_redactions: int = Field(default=0, ge=0)
    secret_findings: int = Field(default=0, ge=0)
    retrieval_sanitizations: int = Field(default=0, ge=0)
    used_grounded_fallback: bool = False
    checks: list[GuardrailCheckRecord] = Field(default_factory=list)


class InputGuardrailDecision(BaseModel):
    """Result returned by GuardrailsService.screen_input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Literal["allow", "sanitize", "block"]
    sanitized_query: str
    category: GuardrailCategory = "clean"
    refusal_message: str | None = None
    pii_redactions: int = Field(default=0, ge=0)
    secret_findings: int = Field(default=0, ge=0)
    checks: list[GuardrailCheckRecord] = Field(default_factory=list)


class StepGuardrailResult(BaseModel):
    """Result returned by GuardrailsService.inspect_step_result for one skill execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: str
    action: Literal["allow", "sanitize", "block"]
    sanitized_result: SkillResult | None = None
    category: GuardrailCategory = "clean"
    block_reason: str | None = None
    pii_redactions: int = Field(default=0, ge=0)
    secret_findings: int = Field(default=0, ge=0)
    injection_neutralizations: int = Field(default=0, ge=0)
    checks: list[GuardrailCheckRecord] = Field(default_factory=list)


class RetrievedGuardrailResult(BaseModel):
    """Result returned by GuardrailsService.inspect_retrieved_bundle before Gemini synthesis."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Literal["allow", "sanitize", "block"]
    sanitized_results_by_step: dict[str, SkillResult] = Field(default_factory=dict)
    sanitized_sources: list[str] = Field(default_factory=list)
    sanitized_incomplete_reasons: dict[str, str] = Field(default_factory=dict)
    category: GuardrailCategory = "clean"
    block_reason: str | None = None
    pii_redactions: int = Field(default=0, ge=0)
    secret_findings: int = Field(default=0, ge=0)
    injection_neutralizations: int = Field(default=0, ge=0)
    checks: list[GuardrailCheckRecord] = Field(default_factory=list)


class OutputGuardrailDecision(BaseModel):
    """Result returned by GuardrailsService.validate_output or sanitize_final_output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Literal["allow", "sanitize", "fallback", "block"]
    final_answer: str
    category: GuardrailCategory = "clean"
    secret_findings: int = Field(default=0, ge=0)
    pii_redactions: int = Field(default=0, ge=0)
    checks: list[GuardrailCheckRecord] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
