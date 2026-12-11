"""Structured Pydantic schemas for Phase 3 intent detection and entity extraction.

Intent detection only interprets natural-language queries; it never authorizes
database access, MCP tool execution, or business operations.
"""

import math
import re
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_text(value: str, *, max_length: int) -> str:
    """Strip control characters, collapse whitespace, and enforce maximum length."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", value)
    normalized = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(normalized) > max_length:
        return normalized[:max_length].rstrip()
    return normalized


class IntentInputError(ValueError):
    """Raised when a user query fails pre-LLM validation or length limits."""


class IntentName(str, Enum):
    """Canonical intents supported by the chatbot, anchored to INTENT_CATALOG."""

    GET_EMPLOYEE_DETAILS = "get_employee_details"
    GET_PROJECTS = "get_projects"
    GET_TASKS = "get_tasks"
    GET_CUSTOMER_ACTIVITY = "get_customer_activity"
    SEARCH_DOCUMENTS = "search_documents"
    COMPARE_PROJECTS_WITH_POLICY = "compare_projects_with_policy"
    GET_DEPARTMENT_INFO = "get_department_info"
    GENERATE_REPORT = "generate_report"
    DRAFT_EMAIL = "draft_email"
    GENERATE_REPORT_AND_DRAFT_EMAIL = "generate_report_and_draft_email"
    LOG_TIMESHEET = "log_timesheet"
    VIEW_TIMESHEETS = "view_timesheets"
    UPDATE_TIMESHEET = "update_timesheet"
    SUBMIT_TIMESHEET = "submit_timesheet"
    APPROVE_TIMESHEET = "approve_timesheet"
    GENERAL_CONVERSATION = "general_conversation"
    AMBIGUOUS = "ambiguous"
    UNSUPPORTED = "unsupported"


EntityFieldName = Literal[
    "employee_name",
    "employee_id",
    "project_name",
    "project_id",
    "project_status",
    "department_name",
    "customer_name",
    "customer_id",
    "task_id",
    "task_status",
    "policy_topic",
    "document_name",
    "search_query",
    "time_period",
    "report_type",
    "report_format",
    "start_date",
    "end_date",
    "group_by",
    "sort_by",
    "recipient_name",
    "recipient_email",
    "email_subject",
    "email_purpose",
    "email_tone",
    "email_body",
    "draft_id",
    "artifact_id",
    "timesheet_id",
    "hours",
    "start_time",
    "end_time",
    "break_minutes",
    "work_date",
    "billable",
    "timesheet_status",
    "timesheet_action",
    "work_description",
    "rejection_reason",
]


class IntentEntities(BaseModel):
    """Canonical structured entities and optional filters extracted from a user query."""

    model_config = ConfigDict(extra="forbid")

    employee_name: str | None = Field(default=None, max_length=200)
    employee_id: str | None = Field(default=None, max_length=100)
    project_name: str | None = Field(default=None, max_length=200)
    project_id: str | None = Field(default=None, max_length=100)
    project_status: (
        Literal["pending", "active", "completed", "on_hold", "delayed", "cancelled", "all"] | None
    ) = None
    department_name: str | None = Field(default=None, max_length=200)
    customer_name: str | None = Field(default=None, max_length=200)
    customer_id: str | None = Field(default=None, max_length=100)
    task_id: str | None = Field(default=None, max_length=100)
    task_status: (
        Literal["pending", "in_progress", "completed", "blocked", "overdue", "all"] | None
    ) = None
    policy_topic: str | None = Field(default=None, max_length=200)
    document_name: str | None = Field(default=None, max_length=200)
    search_query: str | None = Field(default=None, max_length=500)
    time_period: str | None = Field(default=None, max_length=100)
    report_type: str | None = Field(default=None, max_length=64)
    report_format: str | None = Field(default=None, max_length=32)
    start_date: str | None = Field(default=None, max_length=32)
    end_date: str | None = Field(default=None, max_length=32)
    group_by: str | None = Field(default=None, max_length=64)
    sort_by: str | None = Field(default=None, max_length=64)
    recipient_name: str | None = Field(default=None, max_length=200)
    recipient_email: str | None = Field(default=None, max_length=254)
    email_subject: str | None = Field(default=None, max_length=200)
    email_purpose: str | None = Field(default=None, max_length=500)
    email_tone: str | None = Field(default=None, max_length=32)
    email_body: str | None = Field(default=None, max_length=20000)
    draft_id: str | None = Field(default=None, max_length=64)
    artifact_id: str | None = Field(default=None, max_length=64)
    timesheet_id: str | None = Field(default=None, max_length=64)
    hours: float | None = Field(default=None, gt=0.0, le=24.0)
    start_time: str | None = Field(default=None, max_length=16)
    end_time: str | None = Field(default=None, max_length=16)
    break_minutes: int | None = Field(default=None, ge=0, le=480)
    work_date: str | None = Field(default=None, max_length=64)
    billable: bool | None = None
    timesheet_status: str | None = Field(default=None, max_length=32)
    timesheet_action: str | None = Field(default=None, max_length=32)
    work_description: str | None = Field(default=None, max_length=500)
    rejection_reason: str | None = Field(default=None, max_length=500)

    @field_validator(
        "employee_name",
        "employee_id",
        "project_name",
        "project_id",
        "department_name",
        "customer_name",
        "customer_id",
        "policy_topic",
        "document_name",
        "search_query",
        "time_period",
        "start_date",
        "end_date",
        "group_by",
        "sort_by",
        "recipient_name", "recipient_email", "email_subject", "email_purpose",
        "email_tone", "email_body", "draft_id", "artifact_id",
        "timesheet_id", "start_time", "end_time", "work_date",
        "timesheet_status", "timesheet_action", "work_description", "rejection_reason",
        mode="before",
    )
    @classmethod
    def normalize_optional_text(cls, value: object) -> str | None:
        """Convert blank strings to None and sanitize control characters/whitespace."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("Entity values must be strings or null.")
        normalized = sanitize_text(value, max_length=500)
        return normalized or None

    @field_validator("report_type", mode="before")
    @classmethod
    def normalize_report_type(cls, value: object) -> str | None:
        """Normalize report type labels into lower snake_case identifiers."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("report_type must be a string or null.")
        cleaned = value.strip().lower().replace("-", "_").replace(" ", "_")
        return cleaned[:64] or None

    @field_validator("report_format", mode="before")
    @classmethod
    def normalize_report_format(cls, value: object) -> str | None:
        """Normalize common document format names without hiding unknown extensions."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("report_format must be a string or null.")
        cleaned = value.strip().lower().lstrip(".")
        if not cleaned:
            return None
        alias_map = {
            "excel": "xlsx",
            "spreadsheet": "xlsx",
            "word": "docx",
            "doc": "docx",
            "powerpoint": "pptx",
            "ppt": "pptx",
            "slides": "pptx",
            "presentation": "pptx",
            "markdown": "md",
        }
        return alias_map.get(cleaned, cleaned[:32])

    @field_validator("project_status", "task_status", mode="before")
    @classmethod
    def normalize_status_literal(cls, value: object) -> str | None:
        """Normalize status enums to lowercase and convert blank strings to None."""
        if value is None:
            return None
        if isinstance(value, str):
            normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
            return normalized or None
        raise TypeError("Status field must be a string or null.")


class MissingParameterGroup(BaseModel):
    """Consistent representation of a missing required entity or alternative group."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    parameter_group: str = Field(
        min_length=1,
        description="Canonical name of the missing requirement group.",
    )
    accepted_fields: list[EntityFieldName] = Field(
        min_length=1,
        description="IntentEntities field names any one of which satisfies this group.",
    )


class LLMIntentOutput(BaseModel):
    """Structured schema passed directly to Gemini for intent classification."""

    model_config = ConfigDict(extra="forbid")

    intent: IntentName
    entities: IntentEntities = Field(default_factory=IntentEntities)
    required_parameters_missing: list[EntityFieldName] = Field(default_factory=list)
    requires_clarification: bool = False
    clarification_question: str | None = Field(default=None, max_length=300)
    is_supported: bool = True
    confidence: float = Field(ge=0.0, le=1.0)
    classification_summary: str | None = Field(default=None, max_length=300)

    @field_validator("confidence")
    @classmethod
    def ensure_finite_confidence(cls, value: float) -> float:
        """Reject NaN or infinite confidence values."""
        if not math.isfinite(value):
            raise ValueError("Confidence must be a finite number between 0.0 and 1.0.")
        return round(float(value), 4)

    @field_validator("clarification_question", "classification_summary", mode="before")
    @classmethod
    def normalize_output_text(cls, value: object) -> str | None:
        """Sanitize model-generated text fields and collapse blanks to None."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("Model text output fields must be strings or null.")
        normalized = sanitize_text(value, max_length=300)
        return normalized or None


class IntentDetectionResult(BaseModel):
    """Final deterministically validated intent output returned by IntentDetector/API."""

    model_config = ConfigDict(extra="forbid")

    normalized_query: str = Field(min_length=1, max_length=4000)
    intent: IntentName
    entities: IntentEntities
    required_parameters_missing: list[MissingParameterGroup] = Field(default_factory=list)
    requires_clarification: bool
    clarification_question: str | None = Field(default=None, max_length=300)
    is_supported: bool
    confidence: float = Field(ge=0.0, le=1.0)
    is_low_confidence: bool
    classification_summary: str | None = Field(default=None, max_length=300)
