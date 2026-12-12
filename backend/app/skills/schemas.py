"""Typed Pydantic schemas for Phase 4 skills, execution context, and synthetic records."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    WithJsonSchema,
    field_validator,
)

from app.intent.schemas import EntityFieldName, IntentName
from app.reports.schemas import ReportArtifactMetadata


class ExecutionContext(BaseModel):
    """Trusted server-side execution context with deny-by-default permissions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(min_length=1, max_length=64)
    granted_permissions: frozenset[str] = Field(default_factory=frozenset)
    principal_id: str | None = Field(default=None, min_length=1, max_length=200)
    authenticated: bool = False


class InputBinding(BaseModel):
    """Declarative wiring from an upstream skill operation output to a target input field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_skill: str = Field(min_length=1)
    source_operation: str = Field(min_length=1)
    source_output_field: str = Field(min_length=1)
    target_input_field: str = Field(min_length=1)


def _freeze_mapping(value: Mapping[Any, Any]) -> MappingProxyType[Any, Any]:
    return MappingProxyType(dict(value))


class SkillOperationSpec(BaseModel):
    """Declarative immutable specification for how a skill handles a specific IntentName."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    operation: str = Field(min_length=1)
    entity_arg_map: Annotated[
        Mapping[EntityFieldName, str],
        WithJsonSchema({"type": "object", "additionalProperties": {"type": "string"}}),
        PlainSerializer(lambda v: dict(v), return_type=dict[str, str]),
    ] = Field(default_factory=lambda: MappingProxyType({}))
    query_fallback_arg: str | None = None
    depends_on_skills: tuple[str, ...] = ()
    input_bindings: tuple[InputBinding, ...] = ()
    operation_input_schema: type[BaseModel] | None = Field(default=None, exclude=True)
    operation_output_schema: type[BaseModel] | None = Field(default=None, exclude=True)

    @field_validator("entity_arg_map", mode="after")
    @classmethod
    def freeze_entity_arg_map(
        cls, value: Mapping[EntityFieldName, str]
    ) -> MappingProxyType[EntityFieldName, str]:
        """Prevent in-place mutation of entity_arg_map after construction."""
        return _freeze_mapping(value)


class SkillMetadata(BaseModel):
    """Deeply immutable public metadata describing a registered skill."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    name: str
    description: str
    priority: int
    enabled: bool
    supported_intents: tuple[IntentName, ...]
    required_permissions: tuple[str, ...]
    depends_on_skills: tuple[str, ...]
    operations: Annotated[
        Mapping[IntentName, SkillOperationSpec],
        WithJsonSchema({"type": "object", "additionalProperties": {"type": "object"}}),
        PlainSerializer(
            lambda v: {
                (k.value if isinstance(k, IntentName) else str(k)): val.model_dump(mode="json")
                for k, val in v.items()
            },
            return_type=dict[str, Any],
        ),
    ]
    input_schema_name: str
    output_schema_name: str

    @field_validator("operations", mode="after")
    @classmethod
    def freeze_operations_map(
        cls, value: Mapping[IntentName, SkillOperationSpec]
    ) -> MappingProxyType[IntentName, SkillOperationSpec]:
        """Prevent in-place mutation of nested operations mappings."""
        copied = {
            intent: spec.model_copy(deep=False)
            for intent, spec in value.items()
        }
        return MappingProxyType(copied)


class SkillResult(BaseModel):
    """Normalized execution result emitted by any BaseSkill."""

    model_config = ConfigDict(extra="forbid")

    skill_name: str
    operation: str
    summary: str = Field(min_length=1, max_length=1000)
    data: dict[str, Any] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    is_synthetic: bool = True


# --- Typed Domain Record Schemas (validated on provider outputs) ---


class EmployeeRecord(BaseModel):
    """Validated employee record."""

    model_config = ConfigDict(extra="forbid")

    employee_id: str
    name: str
    role: str
    department: str
    email: str
    is_synthetic: Literal[True] = True


class ProjectRecord(BaseModel):
    """Validated project assignment record."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    project_name: str
    owner_employee: str
    owner_employee_id: str
    status: Literal["pending", "active", "completed", "on_hold", "delayed", "cancelled"]
    department: str
    deadline: str
    is_synthetic: Literal[True] = True


class TaskRecord(BaseModel):
    """Validated project task record."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    title: str
    project_name: str
    assignee: str
    status: Literal["pending", "in_progress", "completed", "blocked", "overdue"]
    is_synthetic: Literal[True] = True


class DepartmentRecord(BaseModel):
    """Validated department summary record."""

    model_config = ConfigDict(extra="forbid")

    department_name: str
    head: str
    employee_count: int = Field(ge=0)
    active_projects_count: int = Field(ge=0)
    is_synthetic: Literal[True] = True


class CustomerProfileRecord(BaseModel):
    """Validated CRM customer profile record."""

    model_config = ConfigDict(extra="forbid")

    customer_id: str
    customer_name: str
    tier: str
    account_manager: str
    status: str
    is_synthetic: Literal[True] = True


class CustomerActivityRecord(BaseModel):
    """Validated CRM customer activity item."""

    model_config = ConfigDict(extra="forbid")

    activity_id: str
    date: str
    activity_type: str
    summary: str
    is_synthetic: Literal[True] = True


class DocumentExcerptRecord(BaseModel):
    """Validated policy or knowledge document excerpt."""

    model_config = ConfigDict(extra="forbid")

    document_name: str
    relative_path: str | None = None
    section: str
    policy_topic: str | None = None
    excerpt: str
    relevance_score: float = Field(ge=0.0, le=1.0)
    is_synthetic: bool = True
    document_id: str | None = None
    chunk_id: str | None = None
    chunk_index: int | None = Field(default=None, ge=0)
    page_number: int | None = Field(default=None, ge=1)
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)
    source_citation: str | None = None
    content_sha256: str | None = None


# --- Per-Skill Input & Output Schemas ---


class DatabaseSkillInput(BaseModel):
    """Validated input contract for DatabaseSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal[
        "get_employee_details",
        "get_projects",
        "get_tasks",
        "get_department_info",
    ]
    employee_name: str | None = None
    employee_id: str | None = None
    project_name: str | None = None
    project_status: (
        Literal["pending", "active", "completed", "on_hold", "delayed", "cancelled", "all"] | None
    ) = None
    department_name: str | None = None
    task_status: (
        Literal["pending", "in_progress", "completed", "blocked", "overdue", "all"] | None
    ) = None


class DatabaseSkillOutput(BaseModel):
    """Validated output contract for DatabaseSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    record_count: int = Field(ge=0)
    employees: list[EmployeeRecord] = Field(default_factory=list)
    projects: list[ProjectRecord] = Field(default_factory=list)
    tasks: list[TaskRecord] = Field(default_factory=list)
    departments: list[DepartmentRecord] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    is_synthetic: Literal[True] = True


class APISkillInput(BaseModel):
    """Validated input contract for APISkill."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["get_customer_activity"]
    customer_name: str | None = None
    customer_id: str | None = None
    time_period: str | None = None


class APISkillOutput(BaseModel):
    """Validated output contract for APISkill."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    customer: CustomerProfileRecord | None = None
    activities: list[CustomerActivityRecord] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    is_synthetic: Literal[True] = True


class DocumentSkillInput(BaseModel):
    """Validated input contract for DocumentSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["search_documents"]
    policy_topic: str | None = None
    document_name: str | None = None
    search_query: str | None = None


class DocumentSkillOutput(BaseModel):
    """Validated output contract for DocumentSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    excerpt_count: int = Field(ge=0)
    excerpts: list[DocumentExcerptRecord] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    is_synthetic: bool = True


class AllocationFinding(BaseModel):
    """Structured finding produced by BusinessSkill policy comparison."""

    model_config = ConfigDict(extra="forbid")

    check_name: str
    status: Literal["compliant", "attention_needed", "informational"]
    detail: str


class BusinessSkillInput(BaseModel):
    """Validated input contract for BusinessSkill multi-source workflows."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["compare_projects_with_policy"]
    employee_name: str | None = None
    employee_id: str | None = None
    policy_topic: str | None = None
    document_name: str | None = None
    projects: list[ProjectRecord] = Field(default_factory=list)
    policy_excerpts: list[DocumentExcerptRecord] = Field(default_factory=list)


class BusinessSkillOutput(BaseModel):
    """Validated output contract for BusinessSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    employee_reference: str
    policy_reference: str
    project_count: int = Field(ge=0)
    findings: list[AllocationFinding] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    is_synthetic: Literal[True] = True


class ReportSkillInput(BaseModel):
    """Validated input contract for ReportGenerationSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["generate_report"]
    report_type: str | None = None
    report_format: str | None = None
    department_name: str | None = None
    employee_name: str | None = None
    employee_id: str | None = None
    project_name: str | None = None
    project_id: str | None = None
    project_status: str | None = None
    task_status: str | None = None
    policy_topic: str | None = None
    time_period: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    group_by: str | None = None
    sort_by: str | None = None
    projects: list[ProjectRecord] = Field(default_factory=list)
    policy_excerpts: list[DocumentExcerptRecord] = Field(default_factory=list)


class ReportSkillOutput(BaseModel):
    """Validated output contract for ReportGenerationSkill."""

    model_config = ConfigDict(extra="forbid")

    operation: str
    artifact: ReportArtifactMetadata
    artifact_id: str
    summary_metrics: dict[str, Any] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    is_synthetic: Literal[True] = True


class EmailSkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["draft_email", "generate_report_and_draft_email"]
    recipient_name: str | None = None
    recipient_email: str | None = None
    employee_id: str | None = None
    department_name: str | None = None
    email_subject: str | None = None
    email_purpose: str | None = None
    email_tone: str | None = None
    email_body: str | None = None
    project_name: str | None = None
    project_id: str | None = None
    project_status: str | None = None
    artifact_id: str | None = None
    draft_id: str | None = None


class EmailSkillOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["draft_email"]
    draft: dict[str, Any]
    is_synthetic: bool = True


class TimesheetSkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal[
        "log_timesheet",
        "view_timesheets",
        "update_timesheet",
        "submit_timesheet",
        "approve_timesheet",
    ]
    timesheet_id: str | None = None
    project_name: str | None = None
    project_id: str | None = None
    task_id: str | None = None
    department_name: str | None = None
    hours: float | None = Field(default=None, gt=0.0, le=24.0)
    start_time: str | None = None
    end_time: str | None = None
    break_minutes: int | None = Field(default=None, ge=0, le=480)
    work_date: str | None = None
    time_period: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    billable: bool | None = None
    timesheet_status: str | None = None
    timesheet_action: str | None = None
    work_description: str | None = None
    rejection_reason: str | None = None
    group_by: str | None = None
    raw_query: str | None = None


class TimesheetSkillOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    entry: dict[str, Any] | None = None
    entries: list[dict[str, Any]] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    is_synthetic: bool = True
