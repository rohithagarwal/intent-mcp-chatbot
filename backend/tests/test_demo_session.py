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
