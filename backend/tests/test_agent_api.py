"""FastAPI endpoint tests for Phase 4 Skill-Based Agent routes."""

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.api.agent import get_skill_based_agent
from app.config import Settings
from app.guardrails.service import create_guardrails_service
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.main import build_default_skill_registry, create_app
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from tests.test_agent_orchestrator import ScriptedLLMProvider


def _make_stub_agent(settings: Settings, intent_output: LLMIntentOutput) -> SkillBasedAgent:
    provider = ScriptedLLMProvider(
        intent_output=intent_output,
        synthesis_text="Grounded synthetic answer.",
    )
    llm_service = LLMService(provider=provider, settings=settings)
    intent_service = IntentService(llm_service=llm_service, settings=settings)
    registry = build_default_skill_registry()
    guardrails = create_guardrails_service(settings, llm_service=llm_service)
    executor = SkillExecutor(
        registry,
        guardrails=guardrails,
        settings=settings,
        require_guardrails=(settings.app_env == "production"),
    )
    return SkillBasedAgent(
        intent_service=intent_service,
        llm_service=llm_service,
        registry=registry,
        settings=settings,
        executor=executor,
        guardrails=guardrails,
    )


def test_list_registered_skills_endpoint() -> None:
    """GET /api/v1/agent/skills returns metadata for all four Phase 4 skills."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    with TestClient(app) as client:
        resp = client.get("/api/v1/agent/skills")
    assert resp.status_code == 200
    names = [item["name"] for item in resp.json()]
    assert names == ["api", "business", "database", "document", "email_assistant", "report_generation", "timesheet"]


def test_agent_chat_rejects_client_supplied_permissions_and_invalid_queries() -> None:
    """HTTP callers cannot inject permissions or submit blank/oversized queries."""
    settings = Settings(app_env="test", gemini_api_key=None)
    app = create_app(settings=settings)
    app.dependency_overrides[get_skill_based_agent] = lambda: _make_stub_agent(
        settings,
        LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.9),
    )
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/agent/chat",
                json={"query": "Show all projects", "granted_permissions": ["db:read"]},
            ).status_code
            == 422
        )
        assert client.post("/api/v1/agent/chat", json={"query": "   "}).status_code == 422
        assert client.post("/api/v1/agent/chat", json={"query": "a" * 4001}).status_code == 422


def test_agent_chat_returns_503_when_llm_unconfigured() -> None:
    """POST /api/v1/agent/chat returns 503 cleanly when GEMINI_API_KEY is unset."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    with TestClient(app) as client:
        resp = client.post("/api/v1/agent/chat", json={"query": "Show all projects"})
        assert resp.status_code == 503


def test_agent_chat_enforces_production_vs_demo_permissions() -> None:
    """Production ignores agent_demo_permissions and denies skill execution cleanly."""
    intent_out = LLMIntentOutput(
        intent=IntentName.GET_PROJECTS,
        entities=IntentEntities(employee_name="Rohit", project_status="pending"),
        confidence=0.96,
    )
    prod_settings = Settings(
        app_env="production",
        allow_synthetic_providers_in_production=True,
        gemini_api_key=SecretStr("fake-key"),
        agent_demo_permissions=["db:read", "api:read", "documents:read", "business:execute"],
        agent_granted_permissions=[],
    )
    app_prod = create_app(settings=prod_settings)
    app_prod.dependency_overrides[get_skill_based_agent] = lambda: _make_stub_agent(
        prod_settings, intent_out
    )

    with TestClient(app_prod) as client:
        resp_prod = client.post("/api/v1/agent/chat", json={"query": "Show Rohit's pending projects"})

    assert resp_prod.status_code == 200
    body_prod = resp_prod.json()
    assert body_prod["status"] == "denied"
    assert body_prod["execution_trace"]["overall_status"] == "denied"
    assert body_prod["execution_trace"]["steps"][0]["status"] == "denied"

    # Now verify development mode honors agent_demo_permissions and completes cleanly
    dev_settings = Settings(
        app_env="development",
        gemini_api_key=SecretStr("fake-key"),
        agent_demo_permissions=["db:read"],
        agent_granted_permissions=[],
    )
    app_dev = create_app(settings=dev_settings)
    app_dev.dependency_overrides[get_skill_based_agent] = lambda: _make_stub_agent(
        dev_settings, intent_out
    )

    with TestClient(app_dev) as client:
        resp_dev = client.post("/api/v1/agent/chat", json={"query": "Show Rohit's pending projects"})

    assert resp_dev.status_code == 200
    body_dev = resp_dev.json()
    assert body_dev["status"] == "completed"
    assert body_dev["execution_trace"]["overall_status"] == "success"
    assert body_dev["sources"] == ["synthetic_demo_database:projects"]
