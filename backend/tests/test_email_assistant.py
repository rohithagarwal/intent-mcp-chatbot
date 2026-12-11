import asyncio

from app.services.email_assistant import EmailAssistantService, EmailDraftInput
from app.agent.executor import SkillExecutor
from app.agent.selector import SkillSelector
from app.config import Settings
from app.intent.schemas import IntentDetectionResult, IntentEntities, IntentName
from app.skills.email_skill import EmailAssistantSkill
from app.skills.registry import SkillRegistry
from app.skills.schemas import ExecutionContext
from app.services.recipient_resolution import (
    AmbiguousRecipientError, RecipientResolutionService, UnknownRecipientError,
)
from app.skills.providers.workplace_store import load_workplace_dataset
import pytest


def make(**changes):
    values = {"recipient": "manager@example.test", "subject": "Update", "body": "Project update"}
    values.update(changes)
    return EmailDraftInput(**values)


def test_mock_send_requires_explicit_approval_and_is_idempotent():
    service = EmailAssistantService()
    draft = service.create(make())
    with pytest.raises(ValueError):
        service.send(draft.id, "key-1")
    service.approve(draft.id)
    sent = service.send(draft.id, "key-1")
    assert sent.status == "sent"
    assert sent.result["provider"] == "mock"
    assert "no real email" in sent.result["message"]
    assert service.send(draft.id, "key-2").result == sent.result
    assert len(service.history()) == 1


def test_edit_invalidates_approval_and_cancel_blocks_send():
    service = EmailAssistantService()
    draft = service.create(make())
    service.approve(draft.id)
    service.edit(draft.id, make(subject="Changed"))
    with pytest.raises(ValueError):
        service.send(draft.id, "key")
    service.cancel(draft.id)
    with pytest.raises(ValueError):
        service.approve(draft.id)


def test_invalid_recipient_rejected():
    with pytest.raises(ValueError):
        make(recipient="not-an-address")


def test_email_drafts_approvals_deliveries_and_audit_survive_restart(tmp_path):
    path = tmp_path / "email.sqlite3"
    first = EmailAssistantService(path)
    draft = first.create(make())
    first.edit(draft.id, make(subject="Version two"))
    first.approve(draft.id)
    first.send(draft.id, "restart-key")
    events_before = first.audit(draft.id)
    restarted = EmailAssistantService(path)
    restored = restarted.get(draft.id)
    assert restored.status == "sent" and restored.version == 2
    assert restored.approval_hash is not None
    assert len(restarted.history()) == 1
    assert [e["action"] for e in restarted.audit(draft.id)] == ["created", "edited", "approved", "mock_delivery"]
    assert restarted.send(draft.id, "new-retry-key").result == restored.result
    assert len(restarted.history()) == 1
    assert len(events_before) == 4


def test_email_intent_selects_and_executes_registered_email_skill():
    service = EmailAssistantService()
    registry = SkillRegistry()
    registry.register(EmailAssistantSkill(service))
    intent = IntentDetectionResult(
        normalized_query="Draft an email to rohit.sharma@synthetic-demo.local about the launch",
        intent=IntentName.DRAFT_EMAIL,
        entities=IntentEntities(recipient_email="rohit.sharma@synthetic-demo.local", email_purpose="Launch update"),
        requires_clarification=False,
        is_supported=True,
        confidence=0.99,
        is_low_confidence=False,
    )
    plan = SkillSelector(registry).select(intent)
    assert plan.action == "execute"
    assert plan.steps[0].skill_name == "email_assistant"
    bundle = asyncio.run(SkillExecutor(registry, settings=Settings(app_env="test")).execute(
        plan, ExecutionContext(request_id="email-skill", granted_permissions=frozenset({"email:draft", "db:read"}))
    ))
    assert bundle.trace.overall_status == "success"
    draft_id = bundle.results_by_step[plan.steps[0].step_id].data["draft"]["id"]
    assert service.get(draft_id).recipient == "rohit.sharma@synthetic-demo.local"
def test_recipient_resolution_exact_employee_and_department_head():
    resolver = RecipientResolutionService(load_workplace_dataset())
    employee = resolver.resolve(recipient_name="Rohit Sharma")
    assert employee.employee_id == "EMP-101"
    assert employee.work_email == "rohit.sharma@synthetic-demo.local"
    assert employee.authorized is True
    head = resolver.resolve(department_head=True, department_name="Platform Engineering")
    assert head.full_name == "John Carter"
    assert head.resolution_method == "department_head"


def test_recipient_resolution_rejects_unknown_ambiguous_and_unauthorized():
    resolver = RecipientResolutionService(load_workplace_dataset())
    with pytest.raises(UnknownRecipientError):
        resolver.resolve(recipient_name="Nobody Here")
    with pytest.raises(AmbiguousRecipientError):
        resolver.resolve(recipient_name="Meera")
    with pytest.raises(PermissionError):
        resolver.resolve(recipient_name="Rohit Sharma", authorized_employee_ids={"EMP-999"})


def test_recipient_resolution_rejects_unverified_supplied_email():
    resolver = RecipientResolutionService(load_workplace_dataset())
    with pytest.raises(UnknownRecipientError):
        resolver.resolve(recipient_name="Rohit Sharma", recipient_email="attacker@example.test")


def test_email_skill_adds_only_verified_project_facts():
    from app.skills.email_skill import EmailAssistantSkill
    from app.skills.schemas import EmailSkillInput

    service = EmailAssistantService()
    skill = EmailAssistantSkill(service)
    project = load_workplace_dataset().projects[0]
    context = ExecutionContext(request_id="grounded", granted_permissions=frozenset({"email:draft", "db:read"}))
    result = asyncio.run(skill.execute(EmailSkillInput(operation="draft_email", recipient_name="Rohit Sharma", email_purpose="Project update", project_id=project["project_id"]), context))
    body = result.data["draft"]["body"]
    assert project["project_name"] in body
    assert f"Verified status: {project['status']}" in body
    assert "deadline" not in body.lower() or project["deadline"] in body

    with pytest.raises(Exception, match="could not be resolved uniquely"):
        asyncio.run(skill.execute(EmailSkillInput(operation="draft_email", recipient_name="Rohit Sharma", project_id="PRJ-UNKNOWN"), context))


def test_email_skill_attaches_only_accessible_verified_pdf(tmp_path):
    from reportlab.pdfgen import canvas
    from io import BytesIO
    from app.reports.storage import SecureArtifactStore
    from app.skills.email_skill import EmailAssistantSkill
    from app.skills.schemas import EmailSkillInput

    pdf = BytesIO()
    canvas.Canvas(pdf).save()
    store = SecureArtifactStore(tmp_path)
    artifact = store.save_artifact(title="Delayed projects", report_type="delayed_projects", report_format="pdf", record_count=1, payload=pdf.getvalue())
    service = EmailAssistantService()
    skill = EmailAssistantSkill(service, artifact_store=store)
    ctx = ExecutionContext(request_id="attach", granted_permissions=frozenset({"email:draft", "db:read", "reports:generate"}))
    created = asyncio.run(skill.execute(EmailSkillInput(operation="draft_email", recipient_name="Rohit Sharma", artifact_id=artifact.artifact_id), ctx))
    assert created.data["draft"]["attachments"] == [artifact.artifact_id]
    with pytest.raises(Exception, match="invalid or inaccessible"):
        asyncio.run(skill.execute(EmailSkillInput(operation="draft_email", recipient_name="Rohit Sharma", artifact_id="rep_" + "x" * 24), ctx))
    no_report_permission = ExecutionContext(request_id="attach-denied", granted_permissions=frozenset({"email:draft", "db:read"}))
    with pytest.raises(Exception, match="Permission denied"):
        asyncio.run(skill.execute(EmailSkillInput(operation="draft_email", recipient_name="Rohit Sharma", artifact_id=artifact.artifact_id), no_report_permission))


def test_combined_report_email_agent_plan_generates_and_attaches_pdf(tmp_path):
    from app.main import build_default_skill_registry
    from app.reports.storage import SecureArtifactStore

    mail = EmailAssistantService()
    artifacts = SecureArtifactStore(tmp_path)
    registry = build_default_skill_registry(artifact_store=artifacts, email_service=mail)
    intent = IntentDetectionResult(
        normalized_query="Generate PDF delayed projects report and draft email to AI Engineering department head with it attached",
        intent=IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL,
        entities=IntentEntities(report_type="delayed_projects", report_format="pdf", project_status="delayed", recipient_name="department head", department_name="AI Engineering", email_purpose="Please review the delayed projects report"),
        requires_clarification=False, is_supported=True, confidence=.99, is_low_confidence=False,
    )
    plan = SkillSelector(registry).select(intent)
    assert plan.action == "execute"
    assert [step.skill_name for step in plan.steps] == ["database", "document", "report_generation", "email_assistant"]
    permissions = frozenset({"db:read", "documents:read", "reports:generate", "email:draft"})
    bundle = asyncio.run(SkillExecutor(registry, settings=Settings(app_env="test")).execute(plan, ExecutionContext(request_id="combined-email", granted_permissions=permissions)))
    assert bundle.trace.overall_status == "success", bundle.trace.steps
    draft = mail.get(bundle.results_by_step[plan.steps[-1].step_id].data["draft"]["id"])
    assert draft.recipient == "rohit.sharma@synthetic-demo.local"
    assert len(draft.attachments) == 1
    metadata, content = artifacts.read_artifact_bytes(draft.attachments[0])
    assert metadata.report_format == "pdf"
    assert content.startswith(b"%PDF")
