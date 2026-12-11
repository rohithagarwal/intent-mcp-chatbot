"""Comprehensive Prompt 3 tests for Timesheet Management intents, service, skill, reports, and API."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from app.agent.orchestrator import SkillBasedAgent
from app.config import Settings
from app.guardrails.service import create_guardrails_service
from app.intent.detector import IntentDetector
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.intent.validator import validate_intent_output
from app.llm.schemas import LLMMessage, LLMResponse, LLMUsage
from app.main import build_default_skill_registry, create_app
from app.reports.storage import SecureArtifactStore
from app.services.intent_service import IntentService
from app.services.timesheet_service import TimesheetEntryInput, TimesheetService, compute_working_hours
from app.skills.report_skill import ReportGenerationSkill
from app.skills.schemas import ExecutionContext
from app.skills.timesheet_skill import TimesheetSkill, resolve_relative_date


class _FakeIntentLLM:
    def __init__(self, output: LLMIntentOutput) -> None:
        self._output = output

    async def generate_structured(
        self,
        messages: list[LLMMessage],
        response_schema: type[LLMIntentOutput],
        **_: object,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            data=self._output,
            usage=LLMUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model="gemini-test",
            provider="gemini",
            latency_ms=12.0,
        )

    async def generate_text(self, messages: list[LLMMessage], **_: object) -> LLMResponse:
        return LLMResponse(
            content="Grounded synthetic timesheet response.",
            provider="gemini",
            model="gemini-test",
            usage=LLMUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
        )


def test_compute_working_hours_and_validation() -> None:
    assert compute_working_hours(start_time="09:00", end_time="17:30", break_minutes=30, hours=None) == 8.0
    assert compute_working_hours(start_time=None, end_time=None, break_minutes=0, hours=6.5) == 6.5

    with pytest.raises(ValueError, match="later than start_time"):
        compute_working_hours(start_time="17:00", end_time="09:00", break_minutes=0, hours=None)

    with pytest.raises(ValueError, match="greater than zero"):
        compute_working_hours(start_time="09:00", end_time="09:30", break_minutes=45, hours=None)

    with pytest.raises(ValueError, match="cannot exceed"):
        compute_working_hours(start_time=None, end_time=None, break_minutes=0, hours=18.0)


def test_timesheet_service_lifecycle_versions_idempotency_and_audit(tmp_path) -> None:
    db_path = str(tmp_path / "timesheets.sqlite3")
    svc = TimesheetService(db_path)
    today = date.today().isoformat()

    created = svc.create(
        TimesheetEntryInput(
            project_id="PRJ-201",
            project_name="MCP Gateway Rollout",
            work_date=today,
            start_time="09:00",
            end_time="17:30",
            break_minutes=30,
            description="Implemented gateway middleware",
        ),
        owner_principal="demo:user-a",
        actor_principal="demo:user-a",
    )
    assert created.hours == 8.0
    assert created.version == 1
    assert created.approval_status == "draft"
    assert created.is_synthetic is True
    assert created.simulated_approval is True

    # Duplicate exact entry on same date/project/time/description is rejected
    with pytest.raises(ValueError, match="Duplicate"):
        svc.create(
            TimesheetEntryInput(
                project_id="PRJ-201",
                project_name="MCP Gateway Rollout",
                work_date=today,
                start_time="09:00",
                end_time="17:30",
                break_minutes=30,
                description="Implemented gateway middleware",
            ),
            owner_principal="demo:user-a",
            actor_principal="demo:user-a",
        )

    # Update increments version to 2
    updated = svc.update(
        created.id,
        TimesheetEntryInput(
            project_id="PRJ-201",
            project_name="MCP Gateway Rollout",
            work_date=today,
            hours=6.5,
            description="Updated gateway middleware",
        ),
        owner_principal="demo:user-a",
        actor_principal="demo:user-a",
    )
    assert updated.version == 2
    assert updated.hours == 6.5

    versions = svc.versions(created.id, "demo:user-a")
    assert [v.version for v in versions] == [1, 2]

    # Idempotent submission
    submitted_1 = svc.submit([created.id], idempotency_key="sub-key-1", owner_principal="demo:user-a", actor_principal="demo:user-a")
    submitted_2 = svc.submit([created.id], idempotency_key="sub-key-1", owner_principal="demo:user-a", actor_principal="demo:user-a")
    assert submitted_1[0].approval_status == "pending_approval"
    assert submitted_2[0].approval_status == "pending_approval"

    # Simulated approve, then reopen, then return, then reject
    approved = svc.approve(created.id, owner_principal="demo:user-a", actor_principal="demo:user-a")
    assert approved.approval_status == "approved"
    assert approved.approval_hash is not None

    reopened = svc.reopen(created.id, owner_principal="demo:user-a", actor_principal="demo:user-a")
    assert reopened.approval_status == "returned_for_correction"

    svc.submit([created.id], idempotency_key="sub-key-2", owner_principal="demo:user-a", actor_principal="demo:user-a")
    returned = svc.return_for_correction(
        created.id, "Add task reference", owner_principal="demo:user-a", actor_principal="demo:user-a"
    )
    assert returned.approval_status == "returned_for_correction"
    assert returned.rejection_reason == "Add task reference"

    svc.submit([created.id], idempotency_key="sub-key-3", owner_principal="demo:user-a", actor_principal="demo:user-a")
    rejected = svc.reject(created.id, "Wrong project code", owner_principal="demo:user-a", actor_principal="demo:user-a")
    assert rejected.approval_status == "rejected"

    audit = svc.audit(created.id, "demo:user-a")
    actions = [ev.action for ev in audit]
    assert "created" in actions
    assert "edited" in actions
    assert "submitted" in actions
    assert "approved" in actions
    assert "reopened" in actions
    assert "returned_for_correction" in actions
    assert "rejected" in actions

    # Cross-session isolation
    with pytest.raises(KeyError):
        svc.get(created.id, "demo:user-b")

    svc.close()


def test_validator_enriches_timesheet_hours_and_all_five_intents_validate() -> None:
    raw = LLMIntentOutput(
        intent=IntentName.LOG_TIMESHEET,
        entities=IntentEntities(project_name="MCP Gateway Rollout"),
        confidence=0.92,
        classification_summary="User wants to log 7.5 hours.",
    )
    validated = validate_intent_output(
        "Log 7.5 hours for MCP Gateway Rollout yesterday",
        raw,
        min_confidence=0.55,
    )
    assert validated.intent == IntentName.LOG_TIMESHEET
    assert validated.entities.hours == 7.5
    assert not validated.requires_clarification

    for intent_name, query in [
        (IntentName.VIEW_TIMESHEETS, "Show my timesheets this week"),
        (IntentName.UPDATE_TIMESHEET, "Update my last timesheet to 6 hours"),
        (IntentName.SUBMIT_TIMESHEET, "Submit my draft timesheets"),
        (IntentName.APPROVE_TIMESHEET, "Approve my pending timesheet"),
    ]:
        out = validate_intent_output(
            query,
            LLMIntentOutput(
                intent=intent_name,
                entities=IntentEntities(),
                confidence=0.9,
                classification_summary="Timesheet workflow",
            ),
            min_confidence=0.55,
        )
        assert out.intent == intent_name
        assert not out.requires_clarification


def test_agent_executes_timesheet_skill_and_populates_timesheet_result(tmp_path) -> None:
    svc = TimesheetService(str(tmp_path / "agent_ts.sqlite3"))
    settings = Settings(app_env="development", agent_granted_permissions=["db:read", "documents:read", "timesheet:manage", "reports:generate"])
    registry = build_default_skill_registry(settings, timesheet_service=svc, artifact_store=SecureArtifactStore(root_dir=tmp_path / "artifacts"))
    fake_llm = _FakeIntentLLM(
        LLMIntentOutput(
            intent=IntentName.LOG_TIMESHEET,
            entities=IntentEntities(
                project_name="MCP Gateway Rollout",
                hours=4.5,
                work_date="yesterday",
                work_description="Built timesheet integration",
            ),
            confidence=0.95,
            classification_summary="Log 4.5h timesheet",
        )
    )
    agent = SkillBasedAgent(
        intent_service=IntentService(llm_service=fake_llm, settings=settings),
        registry=registry,
        llm_service=fake_llm,
        guardrails=create_guardrails_service(settings),
        settings=settings,
    )
    ctx = ExecutionContext(
        request_id="req-ts-1",
        principal_id="demo:ts-agent",
        authenticated=True,
        granted_permissions=frozenset({"db:read", "documents:read", "timesheet:manage", "reports:generate"}),
    )

    result = asyncio.run(agent.handle_query("Log 4.5 hours on MCP Gateway Rollout yesterday", ctx))
    assert result.status == "completed"
    assert "timesheet" in result.selected_skills
    assert result.timesheet_result is not None
    assert result.timesheet_result["operation"] == "log_timesheet"
    entry = result.timesheet_result["entry"]
    assert entry["project_id"] == "PRJ-201"
    assert entry["hours"] == 4.5
    assert entry["work_date"] == resolve_relative_date("yesterday")
    assert "owner_principal" not in entry
    svc.close()


def test_timesheet_report_generation_pdf_and_xlsx(tmp_path) -> None:
    store = SecureArtifactStore(root_dir=tmp_path / "reports")
    skill = ReportGenerationSkill(artifact_store=store)
    ctx = ExecutionContext(
        request_id="req-rep-ts",
        principal_id="demo:rep-ts",
        authenticated=True,
        granted_permissions=frozenset({"reports:generate", "db:read"}),
    )
    for fmt in ("pdf", "xlsx"):
        res = asyncio.run(
            skill.execute(
                skill.input_schema(
                    operation="generate_report",
                    report_type="weekly_timesheet",
                    report_format=fmt,
                ),
                ctx,
            )
        )
        assert "artifact" in res.data
        artifact = res.data["artifact"]
        assert artifact["report_format"] == fmt
        assert artifact["record_count"] > 0


def test_timesheets_api_routes_auth_isolation_and_full_workflow(tmp_path) -> None:
    settings = Settings(
        app_env="staging",
        turnstile_enabled=False,
        auth_enabled=False,
        demo_session_enabled=True,
        demo_session_secret=SecretStr("test-demo-secret-32-chars-minimum-123456"),
        agent_granted_permissions=["db:read", "documents:read", "reports:generate", "email:manage", "timesheet:manage"],
        email_database_path=str(tmp_path / "api_ts.sqlite3"),
        reports_artifact_dir=str(tmp_path / "api_artifacts"),
    )
    app = create_app(settings=settings, mcp_client_factory=lambda *_: SimpleNamespace(start=lambda: None, shutdown=lambda: None))
    today = date.today().isoformat()

    with TestClient(app) as client_a, TestClient(app) as client_b:
        # Unauthenticated session bootstrap
        assert client_a.get("/api/v1/timesheets").status_code == 401

        s_a = client_a.post("/api/v1/session/demo")
        assert s_a.status_code == 200
        headers_a = {"Authorization": f"Bearer {s_a.json()['token']}"}
        s_b = client_b.post("/api/v1/session/demo")
        assert s_b.status_code == 200
        headers_b = {"Authorization": f"Bearer {s_b.json()['token']}"}

        # Invalid/tampered token -> 401
        r_bad = client_a.get("/api/v1/timesheets", headers={"Authorization": "Bearer tampered.token"})
        assert r_bad.status_code == 401

        # Create
        r_create = client_a.post(
            "/api/v1/timesheets",
            headers=headers_a,
            json={
                "project_id": "PRJ-202",
                "project_name": "Guardrails Audit Pipeline",
                "work_date": today,
                "hours": 5.0,
                "billable": True,
                "description": "API route verification",
            },
        )
        assert r_create.status_code == 201
        entry_id = r_create.json()["id"]

        # Cross-session isolation -> 404
        assert client_b.get(f"/api/v1/timesheets/{entry_id}", headers=headers_b).status_code == 404
        assert client_b.post(f"/api/v1/timesheets/{entry_id}/approve", headers=headers_b).status_code == 404
        assert client_b.delete(f"/api/v1/timesheets/{entry_id}", headers=headers_b).status_code == 404

        # List & summary
        assert len(client_a.get("/api/v1/timesheets", headers=headers_a).json()) == 1
        summary = client_a.get("/api/v1/timesheets/summary", headers=headers_a).json()
        assert summary["session_entries_count"] == 1
        assert summary["total_entries_count"] >= 700

        # Update -> v2
        r_upd = client_a.put(
            f"/api/v1/timesheets/{entry_id}",
            headers=headers_a,
            json={
                "project_id": "PRJ-202",
                "project_name": "Guardrails Audit Pipeline",
                "work_date": today,
                "hours": 7.0,
                "billable": True,
                "description": "Updated API verification",
            },
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["version"] == 2

        # Submit -> Approve -> Reopen -> Delete
        r_sub = client_a.post(
            "/api/v1/timesheets/submit",
            headers=headers_a,
            json={"entry_ids": [entry_id], "idempotency_key": "idem-api-1"},
        )
        assert r_sub.status_code == 200
        assert r_sub.json()[0]["approval_status"] == "pending_approval"

        r_app = client_a.post(f"/api/v1/timesheets/{entry_id}/approve", headers=headers_a)
        assert r_app.status_code == 200
        assert r_app.json()["approval_status"] == "approved"

        r_reopen = client_a.post(f"/api/v1/timesheets/{entry_id}/reopen", headers=headers_a)
        assert r_reopen.status_code == 200
        assert r_reopen.json()["approval_status"] == "returned_for_correction"

        assert len(client_a.get(f"/api/v1/timesheets/{entry_id}/versions", headers=headers_a).json()) == 3
        assert len(client_a.get(f"/api/v1/timesheets/{entry_id}/audit", headers=headers_a).json()) >= 4

        assert client_a.delete(f"/api/v1/timesheets/{entry_id}", headers=headers_a).status_code == 204
        assert client_a.get(f"/api/v1/timesheets/{entry_id}", headers=headers_a).status_code == 404
