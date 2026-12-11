"""Database skill querying structured employee, project, task, and department records."""

from collections.abc import Mapping
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.mcp.exceptions import MCPBackpressureError
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.providers.protocols import DatabaseDataProvider
from app.skills.schemas import (
    DatabaseSkillInput,
    DatabaseSkillOutput,
    DepartmentRecord,
    EmployeeRecord,
    ExecutionContext,
    ProjectRecord,
    SkillOperationSpec,
    SkillResult,
    TaskRecord,
)


class DatabaseSkill(BaseSkill):
    """Skill for structured business record retrieval via a DatabaseDataProvider."""

    _OPERATIONS: dict[IntentName, SkillOperationSpec] = {
        IntentName.GET_EMPLOYEE_DETAILS: SkillOperationSpec(
            operation="get_employee_details",
            entity_arg_map={
                "employee_name": "employee_name",
                "employee_id": "employee_id",
            },
        ),
        IntentName.GET_PROJECTS: SkillOperationSpec(
            operation="get_projects",
            entity_arg_map={
                "employee_name": "employee_name",
                "employee_id": "employee_id",
                "project_name": "project_name",
                "project_status": "project_status",
                "department_name": "department_name",
            },
        ),
        IntentName.GET_TASKS: SkillOperationSpec(
            operation="get_tasks",
            entity_arg_map={
                "project_name": "project_name",
                "employee_name": "employee_name",
                "employee_id": "employee_id",
                "task_status": "task_status",
            },
        ),
        IntentName.GET_DEPARTMENT_INFO: SkillOperationSpec(
            operation="get_department_info",
            entity_arg_map={"department_name": "department_name"},
        ),
        IntentName.COMPARE_PROJECTS_WITH_POLICY: SkillOperationSpec(
            operation="get_projects",
            entity_arg_map={
                "employee_name": "employee_name",
                "employee_id": "employee_id",
                "project_status": "project_status",
            },
        ),
        IntentName.GENERATE_REPORT: SkillOperationSpec(
            operation="get_projects",
            entity_arg_map={
                "employee_name": "employee_name",
                "employee_id": "employee_id",
                "project_name": "project_name",
                "project_status": "project_status",
                "department_name": "department_name",
            },
        ),
    }
    _OPERATIONS[IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL] = _OPERATIONS[IntentName.GENERATE_REPORT]

    def __init__(self, provider: DatabaseDataProvider) -> None:
        self._provider = provider

    @property
    def name(self) -> str:
        return "database"

    @property
    def description(self) -> str:
        return (
            "Retrieve structured employee profiles, project assignments, tasks, "
            "and department summaries from approved read-only business records."
        )

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS.keys())

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("db:read",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return DatabaseSkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return DatabaseSkillOutput

    async def execute(
        self,
        skill_input: BaseModel,
        context: ExecutionContext,
    ) -> SkillResult:
        """Execute a validated read-only database query through the injected provider."""
        del context  # Permissions are verified by SkillExecutor before calling execute
        try:
            validated_input = DatabaseSkillInput.model_validate(skill_input)
        except ValidationError as exc:
            raise SkillExecutionError("Invalid database skill input parameters.") from exc

        try:
            output = await self._run_operation(validated_input)
        except (MCPBackpressureError, SkillExecutionError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise SkillExecutionError("Database provider operation failed.") from exc

        summary = (
            f"Retrieved {output.record_count} synthetic demonstration record(s) "
            f"for '{validated_input.operation}'."
        )
        return SkillResult(
            skill_name=self.name,
            operation=validated_input.operation,
            summary=summary,
            data=output.model_dump(mode="json"),
            sources=output.sources,
            is_synthetic=output.is_synthetic,
        )

    async def _run_operation(self, req: DatabaseSkillInput) -> DatabaseSkillOutput:
        try:
            if req.operation == "get_employee_details":
                raw = await self._provider.get_employee_details(
                    employee_name=req.employee_name,
                    employee_id=req.employee_id,
                )
                employees = [EmployeeRecord.model_validate(item) for item in raw]
                return DatabaseSkillOutput(
                    operation=req.operation,
                    record_count=len(employees),
                    employees=employees,
                    sources=["synthetic_demo_database:employees"] if employees else [],
                )

            if req.operation == "get_projects":
                raw = await self._provider.get_projects(
                    employee_name=req.employee_name,
                    employee_id=req.employee_id,
                    project_name=req.project_name,
                    project_status=req.project_status,
                    department_name=req.department_name,
                )
                projects = [ProjectRecord.model_validate(item) for item in raw]
                return DatabaseSkillOutput(
                    operation=req.operation,
                    record_count=len(projects),
                    projects=projects,
                    sources=["synthetic_demo_database:projects"] if projects else [],
                )

            if req.operation == "get_tasks":
                raw = await self._provider.get_tasks(
                    project_name=req.project_name,
                    employee_name=req.employee_name,
                    employee_id=req.employee_id,
                    task_status=req.task_status,
                )
                tasks = [TaskRecord.model_validate(item) for item in raw]
                return DatabaseSkillOutput(
                    operation=req.operation,
                    record_count=len(tasks),
                    tasks=tasks,
                    sources=["synthetic_demo_database:tasks"] if tasks else [],
                )

            if req.operation == "get_department_info":
                raw = await self._provider.get_department_info(
                    department_name=req.department_name,
                )
                departments = [DepartmentRecord.model_validate(item) for item in raw]
                return DatabaseSkillOutput(
                    operation=req.operation,
                    record_count=len(departments),
                    departments=departments,
                    sources=["synthetic_demo_database:departments"] if departments else [],
                )
        except ValidationError as exc:
            raise SkillExecutionError("Database provider returned invalid record schema.") from exc

        raise SkillExecutionError(f"Unsupported database operation '{req.operation}'.")
