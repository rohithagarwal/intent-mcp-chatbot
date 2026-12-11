"""Schemas for Phase 4 custom skill-based agent planning, execution, and tracing."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.guardrails.schemas import GuardrailSummary
from app.intent.schemas import IntentDetectionResult, IntentName
from app.llm.schemas import LLMUsage
from app.reports.schemas import ReportArtifactMetadata
from app.skills.schemas import SkillResult


class PlanValidationError(ValueError):
    """Raised when an ExecutionPlan has invalid, duplicate, missing, or cyclic steps."""


class StepInputBinding(BaseModel):
    """Resolved step-level binding from an upstream step output to a target input field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_step_id: str = Field(min_length=1, max_length=64)
    source_skill: str = Field(min_length=1, max_length=64)
    source_operation: str = Field(min_length=1, max_length=100)
    source_output_field: str = Field(min_length=1, max_length=100)
    target_input_field: str = Field(min_length=1, max_length=100)


class PlannedSkillStep(BaseModel):
    """A single planned skill invocation produced by SkillSelector."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: str = Field(min_length=1, max_length=64)
    skill_name: str = Field(min_length=1, max_length=64)
    operation: str = Field(min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    input_bindings: list[StepInputBinding] = Field(default_factory=list)


class ExecutionPlan(BaseModel):
    """Deterministic orchestration plan created before any skill executes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Literal[
        "execute",
        "clarify",
        "reject_unsupported",
        "respond_direct",
        "unavailable",
        "blocked",
    ]
    intent: IntentName
    steps: list[PlannedSkillStep] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=300)


class SkillExecutionRecord(BaseModel):
    """Trace record for a single planned step after execution or pre-execution gating."""

    model_config = ConfigDict(extra="forbid")

    step_id: str
    skill_name: str
    operation: str
    status: Literal["success", "failed", "denied", "skipped", "blocked"]
    depends_on: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0
    sources: list[str] = Field(default_factory=list)
    error: str | None = Field(default=None, max_length=300)


class ExecutionTrace(BaseModel):
    """End-to-end execution trace for auditing and debugging agent workflows."""

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    request_id: str
    intent: IntentName
    action: Literal[
        "execute",
        "clarify",
        "reject_unsupported",
        "respond_direct",
        "unavailable",
        "blocked",
    ]
    selected_skills: list[str] = Field(default_factory=list)
    steps: list[SkillExecutionRecord] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    total_latency_ms: float = 0.0
    overall_status: Literal[
        "success",
        "partial_success",
        "failed",
        "denied",
        "no_op",
        "unavailable",
        "blocked",
    ]
    guardrails: GuardrailSummary | None = None


class ExecutionBundle(BaseModel):
    """Internal result returned by SkillExecutor containing results and trace."""

    model_config = ConfigDict(extra="forbid")

    results_by_step: dict[str, SkillResult] = Field(default_factory=dict)
    trace: ExecutionTrace


class AgentResult(BaseModel):
    """Complete output returned by SkillBasedAgent."""

    model_config = ConfigDict(extra="forbid")

    answer: str
    status: Literal[
        "completed",
        "partial",
        "clarification_required",
        "unsupported",
        "unavailable",
        "denied",
        "failed",
        "blocked",
    ]
    intent_result: IntentDetectionResult
    selected_skills: list[str] = Field(default_factory=list)
    clarification_question: str | None = None
    sources: list[str] = Field(default_factory=list)
    generated_artifacts: list[ReportArtifactMetadata] = Field(default_factory=list)
    email_draft: dict[str, Any] | None = None
    timesheet_result: dict[str, Any] | None = None
    execution_trace: ExecutionTrace
    used_synthesis_fallback: bool = False
    usage: LLMUsage | None = None
