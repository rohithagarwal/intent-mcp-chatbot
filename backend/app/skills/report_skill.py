"""Report generation skill producing verified multi-format downloadable artifacts."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError

from app.guardrails.pii import PIIRedactor
from app.intent.schemas import IntentName
from app.reports.builder import (
    ReportGenerationError,
    build_report_bundle,
    validate_and_resolve_format,
)
from app.reports.formatters import ReportFormatError, format_report_bytes
from app.reports.storage import ArtifactStorageError, SecureArtifactStore
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.providers.workplace_store import WorkplaceDataset
from app.skills.schemas import (
    ExecutionContext,
    InputBinding,
    ReportSkillInput,
    ReportSkillOutput,
    SkillOperationSpec,
    SkillResult,
)


class ReportGenerationSkill(BaseSkill):
    """Generates downloadable PDF/Excel/Word/PPTX/CSV/JSON/MD reports from verified data."""

    _OPERATIONS: dict[IntentName, SkillOperationSpec] = {
        IntentName.GENERATE_REPORT: SkillOperationSpec(
            operation="generate_report",
            entity_arg_map={
                "report_type": "report_type",
                "report_format": "report_format",
                "department_name": "department_name",
                "employee_name": "employee_name",
                "employee_id": "employee_id",
                "project_name": "project_name",
                "project_id": "project_id",
                "project_status": "project_status",
                "task_status": "task_status",
                "policy_topic": "policy_topic",
                "time_period": "time_period",
                "start_date": "start_date",
                "end_date": "end_date",
                "group_by": "group_by",
                "sort_by": "sort_by",
            },
            depends_on_skills=("database", "document"),
            input_bindings=(
                InputBinding(
                    source_skill="database",
                    source_operation="get_projects",
                    source_output_field="projects",
                    target_input_field="projects",
                ),
                InputBinding(
                    source_skill="document",
                    source_operation="search_documents",
                    source_output_field="excerpts",
                    target_input_field="policy_excerpts",
                ),
            ),
        )
    }
    _OPERATIONS[IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL] = _OPERATIONS[IntentName.GENERATE_REPORT]

    def __init__(
        self,
        *,
        artifact_store: SecureArtifactStore | None = None,
        dataset: WorkplaceDataset | None = None,
        pii_redactor: PIIRedactor | None = None,
        require_authenticated_principal: bool = False,
    ) -> None:
        self._artifact_store = artifact_store or SecureArtifactStore()
        self._dataset = dataset
        self._pii_redactor = pii_redactor
        self._require_authenticated_principal = require_authenticated_principal

    @property
    def artifact_store(self) -> SecureArtifactStore:
        return self._artifact_store

    @property
    def name(self) -> str:
        return "report_generation"

    @property
    def description(self) -> str:
        return (
            "Generate downloadable enterprise reports (PDF, Excel, Word, PowerPoint, "
            "CSV, JSON, and Markdown) from verified synthetic workplace records and policies."
        )

    @property
    def priority(self) -> int:
        return 40

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS.keys())

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("reports:generate",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return ReportSkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return ReportSkillOutput

    async def execute(
        self,
        skill_input: BaseModel,
        context: ExecutionContext,
    ) -> SkillResult:
        """Validate report parameters, build analytics deterministically, and store artifact."""
        if self._require_authenticated_principal and (not context.authenticated or not context.principal_id):
            raise SkillExecutionError(
                "Authenticated principal is required for production report generation."
            )

        try:
            validated = ReportSkillInput.model_validate(skill_input)
        except ValidationError as exc:
            raise SkillExecutionError("Invalid report generation parameters.") from exc

        if self._require_authenticated_principal and (not context.authenticated or not context.principal_id):
            raise SkillExecutionError(
                "Authenticated principal is required for production report generation."
            )

        try:
            fmt = validate_and_resolve_format(validated.report_format)
            bundle = build_report_bundle(
                report_type=validated.report_type,
                department_name=validated.department_name,
                employee_name=validated.employee_name,
                employee_id=validated.employee_id,
                project_name=validated.project_name,
                project_id=validated.project_id,
                project_status=validated.project_status,
                task_status=validated.task_status,
                policy_topic=validated.policy_topic,
                time_period=validated.time_period,
                start_date=validated.start_date,
                end_date=validated.end_date,
                group_by=validated.group_by,
                sort_by=validated.sort_by,
                upstream_projects=validated.projects,
                upstream_excerpts=validated.policy_excerpts,
                dataset=self._dataset,
                pii_redactor=self._pii_redactor,
            )
            raw_bytes = format_report_bytes(bundle, fmt)
            artifact = self._artifact_store.save_artifact(
                title=bundle.title,
                report_type=bundle.report_type,
                report_format=fmt,
                record_count=len(bundle.rows),
                payload=raw_bytes,
                owner_principal=context.principal_id or "local-demo",
            )
        except (ReportGenerationError, ReportFormatError, ArtifactStorageError) as exc:
            raise SkillExecutionError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - wrap unexpected formatter error cleanly
            raise SkillExecutionError(f"Report generation failed unexpectedly: {exc}") from exc

        output = ReportSkillOutput(
            operation="generate_report",
            artifact=artifact,
            artifact_id=artifact.artifact_id,
            summary_metrics=bundle.summary_metrics,
            sources=bundle.citations,
            is_synthetic=True,
        )
        metrics_preview = ", ".join(f"{k}={v}" for k, v in list(bundle.summary_metrics.items())[:4])
        return SkillResult(
            skill_name=self.name,
            operation="generate_report",
            summary=(
                f"Generated {fmt.upper()} report '{bundle.title}' "
                f"({len(bundle.rows)} records, {artifact.size_bytes} bytes; {metrics_preview}). "
                f"Download ID: {artifact.artifact_id}"
            ),
            data=output.model_dump(mode="json"),
            sources=bundle.citations,
            is_synthetic=True,
        )
