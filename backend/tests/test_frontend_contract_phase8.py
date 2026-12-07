"""Phase 8 Stage 8C tests: CORS matrix, strict request guards, and OpenAPI-Zod contract parity."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.api.agent import get_skill_based_agent
from app.config import Settings
from app.guardrails.service import create_guardrails_service
from app.intent.schemas import IntentName, LLMIntentOutput
from app.main import build_default_skill_registry, create_app
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from tests.test_agent_orchestrator import ScriptedLLMProvider

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FRONTEND_SCHEMAS_PATH = _REPO_ROOT / "frontend" / "src" / "schemas" / "apiSchemas.ts"


def _make_stub_agent(settings: Settings, intent_output: LLMIntentOutput) -> SkillBasedAgent:
    provider = ScriptedLLMProvider(
        intent_output=intent_output,
        synthesis_text="Grounded synthetic response.",
    )
    llm_service = LLMService(provider=provider, settings=settings)
    intent_service = IntentService(llm_service=llm_service, settings=settings)
    registry = build_default_skill_registry(settings)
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


def _extract_ts_string_array(source: str, const_name: str) -> list[str]:
    pattern = re.compile(
        rf"export\s+const\s+{re.escape(const_name)}\s*=\s*\[(.*?)\]\s+as\s+const;",
        re.DOTALL,
    )
    match = pattern.search(source)
    assert match is not None, f"Could not find {const_name} in {_FRONTEND_SCHEMAS_PATH}"
    return re.findall(r'"([^"]+)"', match.group(1))


def _extract_ts_object_keys(source: str, schema_name: str) -> set[str]:
    pattern = re.compile(
        rf"export\s+const\s+{re.escape(schema_name)}\s*=\s*z\.(?:strictObject|object)\(\{{(.*?)\n\}}\);",
        re.DOTALL,
    )
    match = pattern.search(source)
    assert match is not None, f"Could not find {schema_name} in {_FRONTEND_SCHEMAS_PATH}"
    keys: set[str] = set()
    for line in match.group(1).splitlines():
        key_match = re.match(r"^\s*([a-zA-Z0-9_]+)\s*:", line)
        if key_match:
            keys.add(key_match.group(1))
    return keys


@pytest.mark.parametrize("origin", ["http://localhost:5173", "http://127.0.0.1:5173"])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/health"),
        ("GET", "/api/v1/agent/skills"),
        ("POST", "/api/v1/agent/chat"),
    ],
)
def test_cors_preflight_allows_frontend_origins(
    origin: str,
    method: str,
    path: str,
) -> None:
    """OPTIONS preflight requests from configured frontend origins succeed with expected headers."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    with TestClient(app) as client:
        resp = client.options(
            path,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "Content-Type, X-Request-ID",
            },
        )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == origin
    assert resp.headers.get("access-control-allow-credentials") == "true"
    allow_methods = {
        m.strip().upper()
        for m in resp.headers.get("access-control-allow-methods", "").split(",")
        if m.strip()
    }
    assert {"GET", "POST", "OPTIONS"} <= allow_methods
    allow_headers = {
        h.strip().lower()
        for h in resp.headers.get("access-control-allow-headers", "").split(",")
        if h.strip()
    }
    assert {"content-type", "x-request-id"} <= allow_headers


@pytest.mark.parametrize("origin", ["http://localhost:5173", "http://127.0.0.1:5173"])
def test_cors_actual_get_and_post_requests_succeed_for_frontend_origins(origin: str) -> None:
    """Actual GET /health, GET /api/v1/agent/skills, and POST /api/v1/agent/chat honor CORS."""
    settings = Settings(
        app_env="test",
        gemini_api_key=None,
        agent_granted_permissions=["db:read"],
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_skill_based_agent] = lambda: _make_stub_agent(
        settings,
        LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.95),
    )

    with TestClient(app) as client:
        health_resp = client.get(
            "/health",
            headers={"Origin": origin, "X-Request-ID": "ui-health-1"},
        )
        skills_resp = client.get(
            "/api/v1/agent/skills",
            headers={"Origin": origin, "X-Request-ID": "ui-skills-1"},
        )
        chat_resp = client.post(
            "/api/v1/agent/chat",
            headers={"Origin": origin, "X-Request-ID": "ui-chat-1"},
            json={"query": "Show all projects"},
        )

    assert health_resp.status_code == 200
    assert health_resp.headers.get("access-control-allow-origin") == origin
    assert health_resp.headers.get("x-request-id") == "ui-health-1"

    assert skills_resp.status_code == 200
    assert skills_resp.headers.get("access-control-allow-origin") == origin
    assert skills_resp.headers.get("x-request-id") == "ui-skills-1"

    assert chat_resp.status_code == 200
    assert chat_resp.headers.get("access-control-allow-origin") == origin
    assert chat_resp.headers.get("x-request-id") == "ui-chat-1"
    body = chat_resp.json()
    assert body["status"] == "completed"
    assert body["execution_trace"]["request_id"] == "ui-chat-1"


def test_cors_blocks_disallowed_origin_on_preflight_and_actual_requests() -> None:
    """Unlisted origins do not receive Access-Control-Allow-Origin headers."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    evil_origin = "http://evil.example"
    with TestClient(app) as client:
        preflight = client.options(
            "/api/v1/agent/chat",
            headers={
                "Origin": evil_origin,
                "Access-Control-Request-Method": "POST",
            },
        )
        get_health = client.get("/health", headers={"Origin": evil_origin})

    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers
    assert get_health.status_code == 200
    assert "access-control-allow-origin" not in get_health.headers


@pytest.mark.parametrize(
    "extra_payload",
    [
        {"permissions": ["db:read", "api:read"]},
        {"granted_permissions": ["db:read"]},
        {"roles": ["admin"]},
        {"role": "admin"},
        {"is_admin": True},
        {"environment": "development"},
        {"execution_context": {"request_id": "forged", "granted_permissions": ["db:read"]}},
        {"conversation_history": [{"role": "user", "content": "hi"}]},
        {"bypass_guardrails": True},
    ],
)
def test_agent_chat_strictly_rejects_client_supplied_extra_fields(
    extra_payload: dict[str, object],
) -> None:
    """AgentChatRequest(extra='forbid') returns HTTP 422 on any extra or privilege field."""
    settings = Settings(app_env="test", gemini_api_key=None)
    app = create_app(settings=settings)
    agent = _make_stub_agent(
        settings,
        LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.9),
    )
    handle_query_called = False
    original_handle_query = agent.handle_query

    async def _spy_handle_query(*args: object, **kwargs: object) -> object:
        nonlocal handle_query_called
        handle_query_called = True
        return await original_handle_query(*args, **kwargs)  # type: ignore[arg-type]

    agent.handle_query = _spy_handle_query  # type: ignore[method-assign]
    app.dependency_overrides[get_skill_based_agent] = lambda: agent
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/agent/chat",
            json={"query": "Show all projects", **extra_payload},
        )

    assert resp.status_code == 422
    assert handle_query_called is False


def test_server_permissions_and_secret_isolation_preserved_for_frontend_routes() -> None:
    """Denied server permissions remain denied and backend secrets/DSNs never appear in responses."""
    fake_api_key = "AIzaSyFrontendContractLeakTest1234567890"
    fake_db_url = "postgresql://readonly_user:SuperSecretDbPass@ep-host-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    fake_admin_url = "postgresql://admin_user:AdminTopSecret999@ep-host.us-east-2.aws.neon.tech/neondb?sslmode=require"
    settings = Settings(
        app_env="test",
        gemini_api_key=SecretStr(fake_api_key),
        mcp_database_url=SecretStr(fake_db_url),
        neon_admin_database_url=SecretStr(fake_admin_url),
        mcp_enabled=False,
        agent_granted_permissions=[],
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_skill_based_agent] = lambda: _make_stub_agent(
        settings,
        LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.92),
    )

    with TestClient(app) as client:
        health_text = client.get("/health").text
        skills_text = client.get("/api/v1/agent/skills").text
        chat_resp = client.post("/api/v1/agent/chat", json={"query": "Show active projects"})

    assert chat_resp.status_code == 200
    assert chat_resp.json()["status"] == "denied"
    combined = health_text + skills_text + chat_resp.text
    for secret_fragment in (fake_api_key, "SuperSecretDbPass", "AdminTopSecret999", "neon.tech"):
        assert secret_fragment not in combined


def test_openapi_pydantic_and_frontend_zod_contract_parity() -> None:
    """Backend OpenAPI component schemas and frontend Zod schemas stay strictly aligned."""
    assert _FRONTEND_SCHEMAS_PATH.exists(), f"Missing {_FRONTEND_SCHEMAS_PATH}"
    ts_source = _FRONTEND_SCHEMAS_PATH.read_text(encoding="utf-8")

    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    schemas = app.openapi()["components"]["schemas"]

    # 1. Exact enum / literal array parity
    assert _extract_ts_string_array(ts_source, "AGENT_RESPONSE_STATUSES") == (
        schemas["AgentChatResponse"]["properties"]["status"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "INTENT_NAMES") == (
        schemas["IntentName"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "ENTITY_FIELD_NAMES") == (
        schemas["MissingParameterGroup"]["properties"]["accepted_fields"]["items"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "PROJECT_STATUSES") == (
        schemas["IntentEntities"]["properties"]["project_status"]["anyOf"][0]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "TASK_STATUSES") == (
        schemas["IntentEntities"]["properties"]["task_status"]["anyOf"][0]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "GUARDRAIL_ACTIONS") == (
        schemas["GuardrailCheckRecord"]["properties"]["action"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "GUARDRAIL_STAGES") == (
        schemas["GuardrailCheckRecord"]["properties"]["stage"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "GUARDRAIL_CATEGORIES") == (
        schemas["GuardrailCheckRecord"]["properties"]["category"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "SKILL_EXECUTION_STATUSES") == (
        schemas["SkillExecutionRecord"]["properties"]["status"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "EXECUTION_ACTIONS") == (
        schemas["ExecutionTrace"]["properties"]["action"]["enum"]
    )
    assert _extract_ts_string_array(ts_source, "OVERALL_TRACE_STATUSES") == (
        schemas["ExecutionTrace"]["properties"]["overall_status"]["enum"]
    )

    # 2. Exact object field parity across all shared request/response schemas
    schema_pairs = [
        ("AgentChatRequestSchema", "AgentChatRequest"),
        ("AgentChatResponseSchema", "AgentChatResponse"),
        ("HealthResponseSchema", "HealthResponse"),
        ("IntentEntitiesSchema", "IntentEntities"),
        ("MissingParameterGroupSchema", "MissingParameterGroup"),
        ("IntentDetectionResultSchema", "IntentDetectionResult"),
        ("GuardrailCheckRecordSchema", "GuardrailCheckRecord"),
        ("GuardrailSummarySchema", "GuardrailSummary"),
        ("SkillExecutionRecordSchema", "SkillExecutionRecord"),
        ("ExecutionTraceSchema", "ExecutionTrace"),
        ("LLMUsageSchema", "LLMUsage"),
        ("InputBindingSchema", "InputBinding"),
        ("SkillOperationSpecSchema", "SkillOperationSpec"),
        ("SkillMetadataSchema", "SkillMetadata"),
    ]
    for ts_schema_name, openapi_schema_name in schema_pairs:
        ts_keys = _extract_ts_object_keys(ts_source, ts_schema_name)
        openapi_keys = set(schemas[openapi_schema_name]["properties"].keys())
        assert ts_keys == openapi_keys, (
            f"Field mismatch between {ts_schema_name} and OpenAPI {openapi_schema_name}: "
            f"ts_only={ts_keys - openapi_keys}, backend_only={openapi_keys - ts_keys}"
        )
