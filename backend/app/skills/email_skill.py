"""Email draft skill executed by the existing custom agent pipeline."""
from collections.abc import Mapping
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.reports.storage import ArtifactAccessError, ArtifactNotFoundError, SecureArtifactStore
from app.services.email_assistant import EmailAssistantService, EmailDraftInput
from app.services.recipient_resolution import RecipientResolutionService
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.providers.workplace_store import WorkplaceDataset, load_workplace_dataset
from app.skills.schemas import EmailSkillInput, EmailSkillOutput, ExecutionContext, InputBinding, SkillOperationSpec, SkillResult

_HEAD_TOKENS = {"department head", "the department head", "head of department", "dept head"}


class EmailAssistantSkill(BaseSkill):
    _OPERATIONS = {IntentName.DRAFT_EMAIL: SkillOperationSpec(
        operation="draft_email",
        entity_arg_map={
            "recipient_name": "recipient_name", "recipient_email": "recipient_email",
            "employee_id": "employee_id", "department_name": "department_name",
            "email_subject": "email_subject", "email_purpose": "email_purpose",
            "email_tone": "email_tone", "email_body": "email_body",
            "project_name": "project_name", "project_id": "project_id",
            "project_status": "project_status", "artifact_id": "artifact_id",
            "draft_id": "draft_id",
        },
    )}
    _OPERATIONS[IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL] = SkillOperationSpec(
        operation="draft_email",
        entity_arg_map={
            "recipient_name": "recipient_name", "recipient_email": "recipient_email",
            "employee_id": "employee_id", "department_name": "department_name",
            "email_subject": "email_subject", "email_purpose": "email_purpose",
            "email_tone": "email_tone", "project_name": "project_name",
            "project_id": "project_id", "project_status": "project_status",
        },
        depends_on_skills=("report_generation",),
        input_bindings=(InputBinding(source_skill="report_generation", source_operation="generate_report", source_output_field="artifact_id", target_input_field="artifact_id"),),
    )

    def __init__(
        self,
        service: EmailAssistantService | None,
        dataset: WorkplaceDataset | None = None,
        artifact_store: SecureArtifactStore | None = None,
        *,
        require_authenticated_principal: bool = False,
        enabled: bool = True,
    ) -> None:
        self.service = service
        self.artifact_store = artifact_store
        self.dataset = dataset if dataset is not None else load_workplace_dataset()
        self.recipient_resolver = RecipientResolutionService(self.dataset)
        self.require_authenticated_principal = require_authenticated_principal
        self.enabled = enabled

    @property
    def name(self) -> str:
        return "email_assistant"

    @property
    def description(self) -> str:
        return "Create workplace email drafts. Sending always requires separate explicit human approval."

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS)

    @property
    def priority(self) -> int:
        return 1

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("email:draft", "db:read")

    @property
    def input_schema(self) -> type[BaseModel]:
        return EmailSkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return EmailSkillOutput

    def _ground_project_facts(self, values: EmailSkillInput) -> list[str]:
        """Extract strictly verified project facts from the shared synthetic dataset."""
        assert self.dataset is not None
        projects = list(self.dataset.projects)

        if values.project_id or values.project_name:
            matches = [
                p for p in projects
                if (values.project_id and p.get("project_id", "").casefold() == values.project_id.casefold())
                or (values.project_name and p.get("project_name", "").casefold() == values.project_name.casefold())
            ]
            if len(matches) != 1:
                raise SkillExecutionError("The referenced project could not be resolved uniquely from verified workplace records.")
            project = matches[0]
            if values.project_status and values.project_status != project.get("status"):
                raise SkillExecutionError("The requested project status conflicts with the verified project record.")
            return [
                f"Project: {project['project_name']} ({project['project_id']})",
                f"Department: {project.get('department', 'N/A')}",
                f"Verified status: {project['status']}",
                f"Completion: {project['completion_pct']}%",
                f"Deadline: {project['deadline']}",
            ]

        purpose_lower = (values.email_purpose or "").casefold()
        target_status = values.project_status or ("delayed" if "delayed" in purpose_lower else None)
        if target_status or values.department_name:
            filtered = projects
            if target_status:
                filtered = [p for p in filtered if str(p.get("status", "")).casefold() == target_status.casefold()]
            if values.department_name:
                dept_lower = values.department_name.strip().casefold()
                filtered = [p for p in filtered if str(p.get("department", "")).casefold() == dept_lower]

            scope_label = " ".join(part for part in [values.department_name, target_status] if part) or "matching"
            if not filtered:
                return [f"Verified summary: 0 {scope_label} projects were found in workplace records."]
            lines = [f"Verified summary: {len(filtered)} {scope_label} project(s) found:"]
            for p in filtered[:15]:
                lines.append(
                    f"- {p['project_name']} ({p['project_id']}) | Department: {p.get('department', 'N/A')} | "
                    f"Status: {p.get('status', 'unknown')} | Completion: {p.get('completion_pct', 0)}% | "
                    f"Deadline: {p.get('deadline', 'N/A')}"
                )
            if len(filtered) > 15:
                lines.append(f"... and {len(filtered) - 15} additional matching project(s).")
            return lines

        return []

    async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
        try:
            values = EmailSkillInput.model_validate(skill_input)
            if not self.enabled:
                raise SkillExecutionError("Production email operations are disabled until durable storage and identity are configured.")
            if self.service is None:
                raise SkillExecutionError("Email persistence is not configured.")
            if self.require_authenticated_principal and (not context.authenticated or not context.principal_id):
                raise SkillExecutionError("Authenticated ownership is required for production email operations.")
            if "db:read" not in context.granted_permissions:
                raise SkillExecutionError("Permission denied: db:read is required to resolve a workplace recipient.")
            if self.dataset is None:
                raise SkillExecutionError("Verified workplace information is unavailable; refusing to create an ungrounded draft.")

            owner = context.principal_id or "local-demo"
            if values.draft_id:
                try:
                    existing = self.service.get(values.draft_id, owner)
                except KeyError as exc:
                    raise SkillExecutionError("The referenced email draft was not found.") from exc
                purpose_low = (values.email_purpose or "").casefold()
                if "previous version" in purpose_low or "earlier version" in purpose_low:
                    versions = self.service.versions(values.draft_id, owner)
                    target = versions[-2] if len(versions) >= 2 else existing
                    output = EmailSkillOutput(
                        operation="draft_email",
                        draft=target.model_dump(mode="json", exclude={"owner_principal"}),
                    )
                    return SkillResult(
                        skill_name=self.name,
                        operation="draft_email",
                        summary=f"Showing version v{target.version} of email draft {target.id}.",
                        data=output.model_dump(mode="json"),
                        is_synthetic=True,
                    )
                if "approve" in purpose_low:
                    approved = self.service.approve(values.draft_id, owner_principal=owner)
                    output = EmailSkillOutput(
                        operation="draft_email",
                        draft=approved.model_dump(mode="json", exclude={"owner_principal"}),
                    )
                    return SkillResult(
                        skill_name=self.name,
                        operation="draft_email",
                        summary=f"Approved email draft {approved.id} (v{approved.version}).",
                        data=output.model_dump(mode="json"),
                        is_synthetic=True,
                    )
                attachments = list(existing.attachments)
                if values.artifact_id and values.artifact_id not in attachments:
                    attachments.append(values.artifact_id)
                new_body = values.email_body or existing.body
                if not values.email_body and values.email_purpose:
                    if "shorter" in purpose_low or "concise" in purpose_low:
                        lines = [ln.strip() for ln in existing.body.splitlines() if ln.strip()]
                        new_body = "\n\n".join(lines[:4]) if len(lines) > 4 else existing.body
                    elif "add " in purpose_low or "include " in purpose_low:
                        new_body = f"{existing.body.rstrip()}\n\n{values.email_purpose}"
                next_recipient = (
                    values.recipient_email
                    if values.recipient_email and "@" in values.recipient_email and "REDACTED" not in values.recipient_email
                    else existing.recipient
                )
                updated = self.service.edit(
                    values.draft_id,
                    EmailDraftInput(
                        recipient=next_recipient,
                        cc=existing.cc,
                        bcc=existing.bcc,
                        subject=values.email_subject or existing.subject,
                        body=new_body,
                        tone=values.email_tone or existing.tone,
                        attachments=attachments,
                    ),
                    owner_principal=owner,
                )
                output = EmailSkillOutput(
                    operation="draft_email",
                    draft=updated.model_dump(mode="json", exclude={"owner_principal"}),
                )
                return SkillResult(
                    skill_name=self.name,
                    operation="draft_email",
                    summary=f"Updated email draft {updated.id} to v{updated.version}.",
                    data=output.model_dump(mode="json"),
                    is_synthetic=True,
                )

            rec_clean = (values.recipient_name or "").strip().casefold()
            has_explicit_email = bool(values.recipient_email and values.recipient_email.strip())
            is_head = (
                not has_explicit_email
                and (
                    rec_clean in _HEAD_TOKENS
                    or "department head" in rec_clean
                    or "head of department" in rec_clean
                    or "head of " in rec_clean
                    or "dept head" in rec_clean
                    or (
                        not rec_clean
                        and not values.employee_id
                        and bool(values.department_name)
                    )
                )
            )
            try:
                recipient = self.recipient_resolver.resolve(
                    recipient_name=None if is_head else values.recipient_name,
                    recipient_email=values.recipient_email,
                    employee_id=values.employee_id,
                    department_name=values.department_name,
                    department_head=is_head,
                )
            except Exception as exc:
                raise SkillExecutionError(str(exc)) from exc

            purpose = values.email_purpose or "Workplace update"
            subject = values.email_subject or purpose[:200]
            facts = self._ground_project_facts(values)

            owner = context.principal_id or "local-demo"
            attachments: list[str] = []
            if values.artifact_id:
                if "reports:generate" not in context.granted_permissions or self.artifact_store is None:
                    raise SkillExecutionError("Permission denied: report artifact access is required to attach a report.")
                try:
                    metadata, raw = self.artifact_store.read_artifact_bytes(
                        values.artifact_id, owner_principal=owner
                    )
                except (ArtifactAccessError, ArtifactNotFoundError) as exc:
                    raise SkillExecutionError("The requested report artifact is invalid or inaccessible.") from exc
                if metadata.report_format not in ("pdf", "xlsx") or metadata.size_bytes > 10_000_000 or len(raw) != metadata.size_bytes:
                    raise SkillExecutionError("Only verified PDF or Excel artifacts up to 10 MB can be attached.")
                attachments.append(metadata.artifact_id)
                facts.append(
                    f"Attached report: {metadata.title} ({metadata.report_format.upper()}, "
                    f"{metadata.record_count} records, ID: {metadata.artifact_id})"
                )

            body = values.email_body or (
                f"Hello {recipient.full_name},\n\n{purpose}."
                + ("\n\n" + "\n".join(facts) if facts else "")
                + "\n\nRegards"
            )
            draft = self.service.create(
                EmailDraftInput(
                    recipient=recipient.work_email,
                    subject=subject,
                    body=body,
                    tone=values.email_tone or "professional",
                    attachments=attachments,
                ),
                owner_principal=owner,
            )
            output = EmailSkillOutput(operation="draft_email", draft=draft.model_dump(mode="json", exclude={"owner_principal"}))
        except ValidationError as exc:
            raise SkillExecutionError("Invalid email draft parameters.") from exc
        return SkillResult(
            skill_name=self.name,
            operation="draft_email",
            summary=f"Created email draft {draft.id}; review it before approval.",
            data=output.model_dump(mode="json"),
            is_synthetic=True,
        )
