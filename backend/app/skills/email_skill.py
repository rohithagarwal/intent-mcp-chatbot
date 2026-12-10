"""Email draft skill executed by the existing custom agent pipeline."""
from collections.abc import Mapping
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.services.email_assistant import EmailAssistantService, EmailDraftInput
from app.services.recipient_resolution import RecipientResolutionService
from app.skills.providers.workplace_store import WorkplaceDataset, load_workplace_dataset
from app.reports.storage import ArtifactAccessError, ArtifactNotFoundError, SecureArtifactStore
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.schemas import EmailSkillInput, EmailSkillOutput, ExecutionContext, InputBinding, SkillOperationSpec, SkillResult


class EmailAssistantSkill(BaseSkill):
    _OPERATIONS = {IntentName.DRAFT_EMAIL: SkillOperationSpec(
        operation="draft_email",
        entity_arg_map={"recipient_name": "recipient_name", "recipient_email": "recipient_email", "employee_id": "employee_id", "department_name": "department_name", "email_subject": "email_subject", "email_purpose": "email_purpose", "email_tone": "email_tone", "email_body": "email_body", "project_name": "project_name", "project_id": "project_id", "project_status": "project_status", "artifact_id": "artifact_id"},
    )}
    _OPERATIONS[IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL] = SkillOperationSpec(
        operation="draft_email",
        entity_arg_map={"recipient_name": "recipient_name", "recipient_email": "recipient_email", "employee_id": "employee_id", "department_name": "department_name", "email_subject": "email_subject", "email_purpose": "email_purpose", "email_tone": "email_tone", "project_name": "project_name", "project_id": "project_id", "project_status": "project_status"},
        depends_on_skills=("report_generation",),
        input_bindings=(InputBinding(source_skill="report_generation", source_operation="generate_report", source_output_field="artifact_id", target_input_field="artifact_id"),),
    )

    def __init__(self, service: EmailAssistantService | None, dataset: WorkplaceDataset | None = None, artifact_store: SecureArtifactStore | None = None, *, require_authenticated_principal: bool = False, enabled: bool = True):
        self.service = service
        self.artifact_store = artifact_store
        self.dataset = dataset if dataset is not None else load_workplace_dataset()
        self.recipient_resolver = RecipientResolutionService(self.dataset)
        self.require_authenticated_principal = require_authenticated_principal
        self.enabled = enabled

    @property
    def name(self) -> str: return "email_assistant"
    @property
    def description(self) -> str: return "Create workplace email drafts. Sending always requires separate explicit human approval."
    @property
    def supported_intents(self) -> tuple[IntentName, ...]: return tuple(self._OPERATIONS)
    @property
    def priority(self) -> int: return 1
    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]: return MappingProxyType(self._OPERATIONS)
    @property
    def required_permissions(self) -> tuple[str, ...]: return ("email:draft", "db:read")
    @property
    def input_schema(self) -> type[BaseModel]: return EmailSkillInput
    @property
    def output_schema(self) -> type[BaseModel]: return EmailSkillOutput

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
            is_head = (values.recipient_name or "").strip().casefold() in {"department head", "the department head", "head of department"}
            recipient = self.recipient_resolver.resolve(
                recipient_name=None if is_head else values.recipient_name,
                recipient_email=values.recipient_email,
                employee_id=values.employee_id,
                department_name=values.department_name,
                department_head=is_head,
            )
            purpose = values.email_purpose or "Workplace update"
            subject = values.email_subject or purpose[:200]
            facts: list[str] = []
            if values.project_id or values.project_name:
                projects = list(self.dataset.projects) if self.dataset else []
                matches = [p for p in projects if (values.project_id and p.get("project_id", "").casefold() == values.project_id.casefold()) or (values.project_name and p.get("project_name", "").casefold() == values.project_name.casefold())]
                if len(matches) != 1:
                    raise SkillExecutionError("The referenced project could not be resolved uniquely from verified workplace records.")
                project = matches[0]
                if values.project_status and values.project_status != project.get("status"):
                    raise SkillExecutionError("The requested project status conflicts with the verified project record.")
                facts.extend([f"Project: {project['project_name']} ({project['project_id']})", f"Verified status: {project['status']}", f"Completion: {project['completion_pct']}%", f"Deadline: {project['deadline']}"])
            body = values.email_body or (f"Hello {recipient.full_name},\n\n{purpose}." + ("\n\n" + "\n".join(facts) if facts else "") + "\n\nRegards")
            if self.dataset is None:
                raise SkillExecutionError("Verified workplace information is unavailable; refusing to create an ungrounded draft.")
            attachments: list[str] = []
            if values.artifact_id:
                if "reports:generate" not in context.granted_permissions or self.artifact_store is None:
                    raise SkillExecutionError("Permission denied: report artifact access is required to attach a report.")
                try:
                    metadata, raw = self.artifact_store.read_artifact_bytes(
                        values.artifact_id, owner_principal=context.principal_id or "local-demo"
                    )
                except (ArtifactAccessError, ArtifactNotFoundError) as exc:
                    raise SkillExecutionError("The requested report artifact is invalid or inaccessible.") from exc
                if metadata.report_format not in ("pdf", "xlsx") or metadata.size_bytes > 10_000_000 or len(raw) != metadata.size_bytes:
                    raise SkillExecutionError("Only verified PDF or Excel artifacts up to 10 MB can be attached.")
                attachments.append(metadata.artifact_id)
            draft = self.service.create(EmailDraftInput(
                recipient=recipient.work_email, subject=subject, body=body,
                tone=values.email_tone or "professional", attachments=attachments,
            ), owner_principal=context.principal_id or "local-demo")
            output = EmailSkillOutput(operation="draft_email", draft=draft.model_dump(mode="json", exclude={"owner_principal"}))
        except ValidationError as exc:
            raise SkillExecutionError("Invalid email draft parameters.") from exc
        return SkillResult(skill_name=self.name, operation="draft_email", summary=f"Created email draft {draft.id}; review it before approval.", data=output.model_dump(mode="json"), is_synthetic=True)
