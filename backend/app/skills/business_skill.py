"""Business skill combining multi-source data for policy and workflow analysis."""

from collections.abc import Mapping
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.schemas import (
    AllocationFinding,
    BusinessSkillInput,
    BusinessSkillOutput,
    ExecutionContext,
    InputBinding,
    SkillOperationSpec,
    SkillResult,
)


class BusinessSkill(BaseSkill):
    """Skill executing multi-source business logic over upstream skill outputs."""

    _OPERATIONS: dict[IntentName, SkillOperationSpec] = {
        IntentName.COMPARE_PROJECTS_WITH_POLICY: SkillOperationSpec(
            operation="compare_projects_with_policy",
            entity_arg_map={
                "employee_name": "employee_name",
                "employee_id": "employee_id",
                "policy_topic": "policy_topic",
                "document_name": "document_name",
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

    @property
    def name(self) -> str:
        return "business"

    @property
    def description(self) -> str:
        return (
            "Combine structured project/employee data with company policy excerpts to "
            "produce structured compliance and allocation evaluations."
        )

    @property
    def priority(self) -> int:
        # Composite orchestrating skill takes precedence over single-source skills
        return 50

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS.keys())

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("business:execute",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return BusinessSkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return BusinessSkillOutput

    async def execute(
        self,
        skill_input: BaseModel,
        context: ExecutionContext,
    ) -> SkillResult:
        """Compare employee project assignments against retrieved policy excerpts."""
        del context
        try:
            validated = BusinessSkillInput.model_validate(skill_input)
        except ValidationError as exc:
            raise SkillExecutionError("Invalid business skill input parameters.") from exc

        employee_ref = validated.employee_name or validated.employee_id or "unspecified_employee"
        policy_ref = validated.document_name or validated.policy_topic or "unspecified_policy"

        if not validated.policy_excerpts:
            findings = [
                AllocationFinding(
                    check_name="policy_availability",
                    status="attention_needed",
                    detail=(
                        f"No matching policy excerpts were found for '{policy_ref}'; "
                        "policy compliance cannot be verified."
                    ),
                )
            ]
        else:
            findings = self._evaluate_projects_against_policy(validated)

        sources = list(
            dict.fromkeys(
                [
                    *(["synthetic_demo_database:projects"] if validated.projects else []),
                    *[
                        f"synthetic_demo_docs:{item.document_name} ({item.section})"
                        for item in validated.policy_excerpts
                    ],
                ]
            )
        )
        output = BusinessSkillOutput(
            operation=validated.operation,
            employee_reference=employee_ref,
            policy_reference=policy_ref,
            project_count=len(validated.projects),
            findings=findings,
            sources=sources,
        )
        summary = (
            f"Completed synthetic multi-source comparison for '{employee_ref}' across "
            f"{len(validated.projects)} project(s) and {len(validated.policy_excerpts)} policy excerpt(s)."
        )
        return SkillResult(
            skill_name=self.name,
            operation=validated.operation,
            summary=summary,
            data=output.model_dump(mode="json"),
            sources=sources,
            is_synthetic=output.is_synthetic,
        )

    @staticmethod
    def _evaluate_projects_against_policy(validated: BusinessSkillInput) -> list[AllocationFinding]:
        findings: list[AllocationFinding] = []
        active_or_pending = [
            p for p in validated.projects if p.status in ("active", "pending")
        ]
        pending = [p for p in validated.projects if p.status == "pending"]
        policy_text = " ".join(item.excerpt.lower() for item in validated.policy_excerpts)

        if "at most 2 concurrent active or pending" in policy_text:
            if len(active_or_pending) <= 2:
                findings.append(
                    AllocationFinding(
                        check_name="concurrent_project_limit",
                        status="compliant",
                        detail=(
                            f"Employee has {len(active_or_pending)} active/pending project(s), "
                            "within the synthetic policy limit of 2."
                        ),
                    )
                )
            else:
                findings.append(
                    AllocationFinding(
                        check_name="concurrent_project_limit",
                        status="attention_needed",
                        detail=(
                            f"Employee has {len(active_or_pending)} active/pending projects, "
                            "exceeding the synthetic policy limit of 2."
                        ),
                    )
                )

        if "no more than 1 pending project" in policy_text:
            status_val = "compliant" if len(pending) <= 1 else "attention_needed"
            findings.append(
                AllocationFinding(
                    check_name="pending_project_limit",
                    status=status_val,
                    detail=f"Employee has {len(pending)} pending project(s) (policy limit: 1).",
                )
            )

        if not findings:
            findings.append(
                AllocationFinding(
                    check_name="policy_context_review",
                    status="informational",
                    detail=(
                        f"Retrieved {len(validated.projects)} project(s) alongside "
                        f"{len(validated.policy_excerpts)} policy excerpt(s) for review."
                    ),
                )
            )
        return findings
