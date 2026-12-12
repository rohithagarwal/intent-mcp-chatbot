"""Focused Prompt 4 tests for conversational context looping and multi-turn resolution."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agent.orchestrator import SkillBasedAgent
from app.config import Settings
from app.guardrails.service import create_guardrails_service
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.llm.schemas import LLMMessage, LLMResponse, LLMUsage
from app.main import build_default_skill_registry, create_app
from app.reports.storage import SecureArtifactStore
from app.services.email_assistant import EmailAssistantService
from app.services.intent_service import IntentService
from app.services.timesheet_service import TimesheetService
from app.skills.schemas import ExecutionContext


class _ScriptedMultiTurnLLM:
    def __init__(self, intent_outputs: list[LLMIntentOutput]) -> None:
        self._outputs = list(intent_outputs)
        self.seen_user_prompts: list[str] = []

    async def generate_structured(
        self,
        messages: list[LLMMessage],
        response_schema: type[LLMIntentOutput],
        **_: object,
    ) -> SimpleNamespace:
        self.seen_user_prompts.append(messages[-1].content)
        out = self._outputs.pop(0)
        return SimpleNamespace(
            data=out,
            usage=LLMUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model="gemini-test",
            provider="gemini",
            latency_ms=8.0,
        )

    async def generate_text(self, messages: list[LLMMessage], **_: object) -> LLMResponse:
        return LLMResponse(
            content="Grounded multi-turn response.",
            provider="gemini",
            model="gemini-test",
            usage=LLMUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
        )


def _ctx(principal: str) -> ExecutionContext:
    return ExecutionContext(
        request_id=f"req-{principal}",
        principal_id=principal,
        authenticated=True,
        granted_permissions=frozenset(
            {"db:read", "documents:read", "reports:generate", "email:draft", "email:approve", "timesheet:manage"}
        ),
    )


def _build_agent(tmp_path, outputs: list[LLMIntentOutput]) -> tuple[SkillBasedAgent, _ScriptedMultiTurnLLM, EmailAssistantService]:
    settings = Settings(
        app_env="development",
        agent_granted_permissions=["db:read", "documents:read", "reports:generate", "email:draft", "email:approve", "timesheet:manage"],
    )
    email_svc = EmailAssistantService(str(tmp_path / "email.sqlite3"))
    registry = build_default_skill_registry(
        settings,
        artifact_store=SecureArtifactStore(root_dir=tmp_path / "artifacts"),
        email_service=email_svc,
        timesheet_service=TimesheetService(str(tmp_path / "ts.sqlite3")),
    )
    llm = _ScriptedMultiTurnLLM(outputs)
    agent = SkillBasedAgent(
        intent_service=IntentService(llm_service=llm, settings=settings),
        registry=registry,
        llm_service=llm,
        guardrails=create_guardrails_service(settings),
        settings=settings,
    )
    return agent, llm, email_svc


def test_project_followup_department_owner_and_report(tmp_path) -> None:
    agent, llm, _ = _build_agent(
        tmp_path,
        [
            LLMIntentOutput(
                intent=IntentName.GET_PROJECTS,
                entities=IntentEntities(project_status="delayed"),
                confidence=0.95,
                classification_summary="List delayed projects",
            ),
            LLMIntentOutput(
                intent=IntentName.GET_PROJECTS,
                entities=IntentEntities(),
                confidence=0.90,
                classification_summary="Follow up on which department has the most",
            ),
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(report_format="pdf"),
                confidence=0.92,
                classification_summary="Generate PDF of those projects",
            ),
        ],
    )
    ctx = _ctx("demo:proj-user")

    r1 = asyncio.run(agent.handle_query("Show me all delayed projects.", ctx))
    assert r1.status == "completed"

    r2 = asyncio.run(agent.handle_query("Which department has the most?", ctx))
    assert r2.status == "completed"
    assert r2.intent_result.entities.project_status == "delayed"
    assert "<conversation_context>" in llm.seen_user_prompts[1]

    r3 = asyncio.run(agent.handle_query("Generate a PDF of those projects.", ctx))
    assert r3.status == "completed"
    assert r3.generated_artifacts
    assert r3.generated_artifacts[0].report_format == "pdf"


def test_email_clarification_merge_and_followup_draft_editing(tmp_path) -> None:
    agent, _, email_svc = _build_agent(
        tmp_path,
        [
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL,
                entities=IntentEntities(project_status="delayed", report_format="pdf"),
                required_parameters_missing=["recipient_email"],
                requires_clarification=True,
                clarification_question="Which recipient should I use?",
                confidence=0.9,
                classification_summary="Composite report and email",
            ),
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT_AND_DRAFT_EMAIL,
                entities=IntentEntities(
                    project_status="delayed",
                    report_format="pdf",
                    recipient_email="rohith@gmail.com",
                ),
                confidence=0.95,
                classification_summary="Continue composite report and email",
            ),
            LLMIntentOutput(
                intent=IntentName.DRAFT_EMAIL,
                entities=IntentEntities(email_tone="formal", email_subject="Updated Delay Summary"),
                confidence=0.92,
                classification_summary="Edit active email draft",
            ),
            LLMIntentOutput(
                intent=IntentName.DRAFT_EMAIL,
                entities=IntentEntities(email_purpose="Show the previous version"),
                confidence=0.90,
                classification_summary="Show previous version",
            ),
        ],
    )
    ctx = _ctx("demo:email-user")

    r1 = asyncio.run(
        agent.handle_query("Generate a PDF report of delayed projects and draft an email summarizing the delays.", ctx)
    )
    assert r1.status == "clarification_required"

    # Follow-up with recipient email preserves composite task
    r2 = asyncio.run(agent.handle_query("rohith@gmail.com", ctx))
    assert r2.status == "completed"
    assert r2.generated_artifacts
    assert r2.email_draft is not None
    draft_id = r2.email_draft["id"]
    assert email_svc.get(draft_id, "demo:email-user").recipient == "rohith@gmail.com"

    # Edit draft in-place (v2), preserving recipient and attachments
    r3 = asyncio.run(agent.handle_query("Change the subject to Updated Delay Summary and make it formal.", ctx))
    assert r3.status == "completed"
    assert r3.email_draft is not None
    assert r3.email_draft["id"] == draft_id
    assert r3.email_draft["version"] == 2
    assert r3.email_draft["subject"] == "Updated Delay Summary"

    # Show previous version (v1)
    r4 = asyncio.run(agent.handle_query("Show the previous version.", ctx))
    assert r4.status == "completed"
    assert r4.email_draft is not None
    assert r4.email_draft["version"] == 1


def test_timesheet_followup_and_report_same_period(tmp_path) -> None:
    agent, _, _ = _build_agent(
        tmp_path,
        [
            LLMIntentOutput(
                intent=IntentName.VIEW_TIMESHEETS,
                entities=IntentEntities(time_period="this week"),
                confidence=0.94,
                classification_summary="View weekly timesheets",
            ),
            LLMIntentOutput(
                intent=IntentName.GENERATE_REPORT,
                entities=IntentEntities(report_format="xlsx"),
                confidence=0.91,
                classification_summary="Generate Excel report for same period",
            ),
        ],
    )
    ctx = _ctx("demo:ts-user")

    r1 = asyncio.run(agent.handle_query("Show my timesheets for this week.", ctx))
    assert r1.status == "completed"

    r2 = asyncio.run(agent.handle_query("Generate an Excel report for the same period.", ctx))
    assert r2.status == "completed"
    assert r2.intent_result.entities.report_type == "timesheet"
    assert r2.intent_result.entities.time_period == "this week"
    assert r2.generated_artifacts[0].report_format == "xlsx"


def test_unrelated_topic_isolation_and_cross_session_boundary(tmp_path) -> None:
    agent, llm, _ = _build_agent(
        tmp_path,
        [
            LLMIntentOutput(
                intent=IntentName.GET_PROJECTS,
                entities=IntentEntities(project_status="delayed"),
                confidence=0.95,
                classification_summary="List delayed projects",
            ),
            LLMIntentOutput(
                intent=IntentName.UNSUPPORTED,
                entities=IntentEntities(),
                is_supported=False,
                confidence=0.95,
                classification_summary="Unrelated Kubernetes question",
            ),
            LLMIntentOutput(
                intent=IntentName.GET_PROJECTS,
                entities=IntentEntities(),
                confidence=0.9,
                classification_summary="Session B query",
            ),
        ],
    )
    ctx_a = _ctx("demo:session-a")
    ctx_b = _ctx("demo:session-b")

    r_a1 = asyncio.run(agent.handle_query("Show delayed projects.", ctx_a))
    assert r_a1.status == "completed"

    # Unrelated topic must not inherit delayed project entities
    r_a2 = asyncio.run(agent.handle_query("Explain Kubernetes.", ctx_a))
    assert r_a2.status == "unsupported"
    assert r_a2.intent_result.entities.project_status is None

    # Cross-session isolation: session B must not see session A's context
    r_b = asyncio.run(agent.handle_query("Which department has the most?", ctx_b))
    assert "<conversation_context>" not in llm.seen_user_prompts[2]
    assert r_b.intent_result.entities.project_status is None


def test_agent_context_reset_endpoint(tmp_path) -> None:
    settings = Settings(
        app_env="staging",
        turnstile_enabled=False,
        auth_enabled=False,
        demo_session_enabled=True,
        demo_session_secret=SecretStr("test-demo-secret-32-chars-minimum-123456"),
        email_database_path=str(tmp_path / "reset_ctx.sqlite3"),
        reports_artifact_dir=str(tmp_path / "reset_artifacts"),
    )
    app = create_app(settings=settings, mcp_client_factory=lambda *_: SimpleNamespace(start=lambda: None, shutdown=lambda: None))
    with TestClient(app) as client:
        s = client.post("/api/v1/session/demo")
        assert s.status_code == 200
        headers = {"Authorization": f"Bearer {s.json()['token']}"}
        r = client.post("/api/v1/agent/context/reset", headers=headers)
        assert r.status_code == 200
        assert r.json() == {"cleared": True}
