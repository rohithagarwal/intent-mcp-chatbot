"""Tests for signed anonymous demo sessions, isolation, and department-head intent resolution."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
import jwt
import pytest

from app.config import Settings
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.intent.validator import validate_intent_output
from app.main import create_app
from app.security.demo_session import DEMO_SESSION_AUDIENCE, DEMO_SESSION_ISSUER


@pytest.fixture()
def demo_client(tmp_path) -> TestClient:
    settings = Settings(
        app_env="test",
        demo_session_enabled=True,
        demo_session_secret="test-demo-session-signing-secret-32chars",
        demo_session_ttl_seconds=3600,
        agent_granted_permissions=[
            "db:read",
            "documents:read",
            "business:execute",
            "reports:generate",
            "email:draft",
            "email:approve",
            "email:send",
        ],
        email_database_path=str(tmp_path / "email_demo.sqlite3"),
        reports_storage_dir=str(tmp_path / "artifacts"),
        mcp_enabled=False,
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        yield client


def test_demo_session_mint_inspect_and_reject_invalid_tokens(demo_client: TestClient) -> None:
    created = demo_client.post("/api/v1/session/demo")
    assert created.status_code == 200
    payload = created.json()
    assert payload["mode"] == "public_demo"
    assert payload["session_id"].startswith("demo_")
    assert payload["token"]

    inspected = demo_client.get(
        "/api/v1/session/demo",
        headers={"Authorization": f"Bearer {payload['token']}"},
    )
    assert inspected.status_code == 200
    assert inspected.json()["session_id"] == payload["session_id"]

    # Missing token -> 401
    assert demo_client.get("/api/v1/email/drafts").status_code == 401

    # Tampered token -> 401
    assert (
        demo_client.get(
            "/api/v1/email/drafts",
            headers={"Authorization": "Bearer tampered.jwt.token"},
        ).status_code
        == 401
    )

    # Expired token -> 401
    expired_token = jwt.encode(
        {
            "sid": payload["session_id"],
            "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
            "iss": DEMO_SESSION_ISSUER,
            "aud": DEMO_SESSION_AUDIENCE,
            "typ": "demo_session",
        },
        "test-demo-session-signing-secret-32chars",
        algorithm="HS256",
    )
    assert (
        demo_client.get(
            "/api/v1/email/drafts",
            headers={"Authorization": f"Bearer {expired_token}"},
        ).status_code
        == 401
    )


def test_demo_session_cross_session_isolation_and_reset(demo_client: TestClient) -> None:
    sess_a = demo_client.post("/api/v1/session/demo").json()
    sess_b = demo_client.post("/api/v1/session/demo").json()
    headers_a = {"Authorization": f"Bearer {sess_a['token']}"}
    headers_b = {"Authorization": f"Bearer {sess_b['token']}"}

    draft_resp = demo_client.post(
        "/api/v1/email/drafts",
        headers=headers_a,
        json={
            "recipient": "rohit.sharma@example.test",
            "subject": "Delayed projects summary",
            "body": "Summary of delayed synthetic projects.",
            "tone": "professional",
        },
    )
    assert draft_resp.status_code == 201
    draft_id = draft_resp.json()["id"]

    # Session A can read its draft; Session B cannot.
    assert demo_client.get(f"/api/v1/email/drafts/{draft_id}", headers=headers_a).status_code == 200
    assert demo_client.get(f"/api/v1/email/drafts/{draft_id}", headers=headers_b).status_code == 404
    assert demo_client.post(f"/api/v1/email/drafts/{draft_id}/approve", headers=headers_b).status_code == 404
    assert demo_client.delete(f"/api/v1/email/drafts/{draft_id}", headers=headers_b).status_code == 404

    # Reset Session A clears non-sent drafts and returns a new session ID.
    reset_resp = demo_client.post("/api/v1/session/demo/reset", headers=headers_a)
    assert reset_resp.status_code == 200
    new_sess = reset_resp.json()
    assert new_sess["session_id"] != sess_a["session_id"]
    assert (
        demo_client.get(
            "/api/v1/email/drafts",
            headers={"Authorization": f"Bearer {new_sess['token']}"},
        ).json()
        == []
    )


def test_department_head_composite_intent_infers_department_without_clarification() -> None:
    llm_out = LLMIntentOutput(
        intent=IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL,
        entities=IntentEntities(
            report_type="delayed_projects",
            report_format="pdf",
            recipient_name="AI Engineering department head",
            department_name=None,
            email_purpose="summarize the delays",
        ),
        required_parameters_missing=["department_name"],
        requires_clarification=True,
        clarification_question="Which department?",
        confidence=0.92,
    )
    result = validate_intent_output(
        "Generate a PDF report of delayed projects and draft an email to the AI Engineering department head summarizing the delays.",
        llm_out,
    )
    assert result.entities.department_name == "AI Engineering"
    assert result.requires_clarification is False
    assert result.required_parameters_missing == []


def test_generic_department_head_without_department_still_requests_clarification() -> None:
    llm_out = LLMIntentOutput(
        intent=IntentName.DRAFT_EMAIL,
        entities=IntentEntities(
            recipient_name="department head",
            department_name=None,
            email_purpose="project update",
        ),
        required_parameters_missing=[],
        requires_clarification=False,
        confidence=0.88,
    )
    result = validate_intent_output("Draft an email to the department head about project updates.", llm_out)
    assert result.requires_clarification is True
    assert any(g.parameter_group == "department_identifier" for g in result.required_parameters_missing)


def test_external_mock_recipient_resolution_allows_validated_address() -> None:
    from app.services.recipient_resolution import RecipientResolutionService

    resolver = RecipientResolutionService()
    resolved = resolver.resolve(recipient_name="Rohith", recipient_email="rohith@gmail.com")
    assert resolved.work_email == "rohith@gmail.com"
    assert resolved.resolution_method == "external_mock"
    assert resolved.authorized is True


def test_scenario1_department_head_even_when_llm_leaves_recipient_name_none() -> None:
    llm_out = LLMIntentOutput(
        intent=IntentName.DRAFT_EMAIL,
        entities=IntentEntities(
            department_name="AI Engineering",
            recipient_name=None,
            recipient_email=None,
            email_purpose="project update",
        ),
        required_parameters_missing=["recipient_name"],
        requires_clarification=True,
        clarification_question="What is the name or email address of the AI Engineering department head?",
        confidence=0.91,
    )
    result = validate_intent_output("Draft an email to the AI Engineering department head.", llm_out)
    assert result.entities.department_name == "AI Engineering"
    assert result.entities.recipient_name == "AI Engineering department head"
    assert result.requires_clarification is False
    assert result.required_parameters_missing == []


def test_scenario2_explicit_mailto_email_extracted_and_prioritized_over_head(tmp_path) -> None:
    import asyncio
    from app.services.email_assistant import EmailAssistantService
    from app.skills.email_skill import EmailAssistantSkill
    from app.skills.schemas import EmailSkillInput, ExecutionContext

    llm_out = LLMIntentOutput(
        intent=IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL,
        entities=IntentEntities(
            report_type="delayed_projects",
            report_format="pdf",
            department_name="AI Engineering",
            recipient_name="AI Engineering department head",
            recipient_email=None,
            email_purpose="summarize the delays",
        ),
        required_parameters_missing=["recipient_email"],
        requires_clarification=True,
        clarification_question="Who is the recipient for the email draft?",
        confidence=0.93,
    )
    query = (
        "Generate a PDF report of delayed projects and draft an email to the AI Engineering "
        "department head summarizing the delays. [rohith@gmail.com](mailto:rohith@gmail.com)"
    )
    validated = validate_intent_output(query, llm_out)
    assert validated.entities.recipient_email == "rohith@gmail.com"
    assert validated.requires_clarification is False
    assert validated.required_parameters_missing == []

    svc = EmailAssistantService(str(tmp_path / "email_s2.sqlite3"))
    skill = EmailAssistantSkill(service=svc, require_authenticated_principal=True)
    skill_input = EmailSkillInput(
        operation="draft_email",
        recipient_name=validated.entities.recipient_name,
        recipient_email=validated.entities.recipient_email,
        department_name=validated.entities.department_name,
        email_purpose=validated.entities.email_purpose,
    )
    ctx = ExecutionContext(
        request_id="req-s2",
        granted_permissions=frozenset({"db:read", "email:draft"}),
        principal_id="demo-session#demo_11112222333344445555666677778888",
        authenticated=True,
    )
    res = asyncio.run(skill.execute(skill_input, ctx))
    assert res.skill_name == "email_assistant"
    assert res.data["draft"]["recipient"] == "rohith@gmail.com"


def test_guardrails_pii_redaction_preserves_explicit_email_for_local_draft(tmp_path) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from app.agent.orchestrator import SkillBasedAgent
    from app.guardrails.schemas import PIIPolicy
    from app.guardrails.service import GuardrailsService
    from app.intent.detector import IntentDetectionExecution
    from app.services.email_assistant import EmailAssistantService
    from app.skills.email_skill import EmailAssistantSkill
    from app.skills.registry import SkillRegistry
    from app.skills.schemas import ExecutionContext

    guardrails = GuardrailsService(pii_policy=PIIPolicy(enabled=True, allow_synthetic_demo_emails=False))
    svc = EmailAssistantService(str(tmp_path / "email_guardrails.sqlite3"))
    registry = SkillRegistry()
    registry.register(EmailAssistantSkill(service=svc, require_authenticated_principal=True))

    # Simulate IntentService receiving PII-redacted query and returning redacted entities
    detected = validate_intent_output(
        "Draft an email to [REDACTED_EMAIL]",
        LLMIntentOutput(
            intent=IntentName.DRAFT_EMAIL,
            entities=IntentEntities(recipient_name="AI Engineering department head", recipient_email=None),
            required_parameters_missing=[],
            requires_clarification=False,
            confidence=0.92,
        ),
    )
    intent_service = MagicMock()
    intent_service.detect_intent = AsyncMock(
        return_value=MagicMock(result=detected, provider="gemini", model="test", usage=None, latency_ms=5.0)
    )
    llm_service = MagicMock()
    llm_service.generate_text = AsyncMock(return_value=MagicMock(text="Draft created.", usage=None, model="test"))

    agent = SkillBasedAgent(
        intent_service=intent_service,
        llm_service=llm_service,
        registry=registry,
        settings=Settings(app_env="test"),
        guardrails=guardrails,
    )
    ctx = ExecutionContext(
        request_id="req-g1",
        granted_permissions=frozenset({"db:read", "email:draft"}),
        principal_id="demo-session#demo_11112222333344445555666677778888",
        authenticated=True,
    )
    res = asyncio.run(
        agent.handle_query(
            "Draft an email to the AI Engineering department head. Send to rohith@gmail.com.",
            context=ctx,
        )
    )
    assert res.status == "completed"
    assert svc.list("demo-session#demo_11112222333344445555666677778888")[0].recipient == "rohith@gmail.com"
