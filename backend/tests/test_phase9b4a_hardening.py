"""Stage 9B-4A tests: pluggable identity, permission isolation, API skill disabling, HSTS parity, and packaging hygiene."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.requests import Request

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.api.dependencies import get_request_execution_context
from app.config import Settings
from app.guardrails.service import create_guardrails_service
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.llm.base import BaseLLMProvider
from app.llm.schemas import EmbeddingRequest, EmbeddingResponse, LLMRequest, LLMResponse
from app.main import build_default_skill_registry, create_app
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.schemas import ExecutionContext

_BACKEND_DIR = Path(__file__).resolve().parent.parent


class _ScriptedLLM(BaseLLMProvider):
    def __init__(self, intent: IntentName, entities: IntentEntities | None = None) -> None:
        self._intent = intent
        self._entities = entities or IntentEntities()

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def generate(self, request: LLMRequest) -> LLMResponse:
        if request.response_schema is not None:
            payload = LLMIntentOutput(
                intent=self._intent,
                entities=self._entities,
                confidence=0.95,
            )
            return LLMResponse(content=payload.model_dump_json(), provider="gemini", model="m")
        return LLMResponse(content="Synthesized response.", provider="gemini", model="m")

    async def embed_texts(self, request: EmbeddingRequest) -> EmbeddingResponse:
        del request
        raise AssertionError("Embeddings unused in this test")

    async def aclose(self) -> None:
        return None


def _attach_agent(
    app: Any,
    settings: Settings,
    intent: IntentName,
    entities: IntentEntities | None = None,
    *,
    mcp_manager: Any | None = None,
) -> dict[str, ExecutionContext]:
    captured: dict[str, ExecutionContext] = {}
    registry = build_default_skill_registry(settings, mcp_client_manager=mcp_manager)
    llm = LLMService(provider=_ScriptedLLM(intent, entities), settings=settings)
    guardrails = create_guardrails_service(settings, llm_service=llm)
    executor = SkillExecutor(
        registry,
        guardrails=guardrails,
        settings=settings,
        require_guardrails=(settings.app_env == "production"),
    )
    agent = SkillBasedAgent(
        intent_service=IntentService(llm_service=llm, settings=settings),
        llm_service=llm,
        registry=registry,
        settings=settings,
        executor=executor,
        guardrails=guardrails,
    )
    orig_handle = agent.handle_query

    async def _wrapped_handle_query(query: str, ctx: ExecutionContext) -> Any:
        captured["context"] = ctx
        return await orig_handle(query, ctx)

    agent.handle_query = _wrapped_handle_query  # type: ignore[method-assign]
    app.state.skill_registry = registry
    app.state.llm_service = llm
    app.state.intent_service = IntentService(llm_service=llm, settings=settings)
    app.state.guardrails = guardrails
    app.state.agent = agent
    return captured


def _fake_mcp_client(cfg: Any) -> Any:
    class _FakeMCPClient:
        async def __aenter__(self) -> _FakeMCPClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def list_tools(self, cursor: str | None = None) -> SimpleNamespace:
            del cursor
            if cfg.name == "database_server":
                tools = [
                    SimpleNamespace(
                        name="db_get_projects",
                        description="",
                        input_schema={"type": "object"},
                    )
                ]
            elif cfg.name == "document_server":
                tools = [
                    SimpleNamespace(
                        name="doc_search_documents",
                        description="",
                        input_schema={"type": "object"},
                    ),
                    SimpleNamespace(
                        name="doc_list_documents",
                        description="",
                        input_schema={"type": "object"},
                    ),
                ]
            else:
                tools = []
            return SimpleNamespace(tools=tools, next_cursor=None)

        async def read_resource(self, uri: str) -> SimpleNamespace:
            del uri
            return SimpleNamespace(contents=[SimpleNamespace(text='{"status": "ok"}')])

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> SimpleNamespace:
            del name, arguments
            return SimpleNamespace(is_error=False, content=[], structured_content={"projects": [], "count": 0})

    return _FakeMCPClient()


class TestPluggableExecutionContext:
    def test_permissions_cannot_be_supplied_or_elevated_by_client_requests(self) -> None:
        prod_settings = Settings(
            _env_file=None,
            app_env="production",
            allow_synthetic_providers_in_production=True,
            agent_demo_permissions=["db:read", "api:read", "documents:read", "business:execute"],
            agent_granted_permissions=[],
        )
        app = create_app(settings=prod_settings)
        with TestClient(app) as client:
            captured = _attach_agent(app, prod_settings, IntentName.GET_PROJECTS)

            # 1. Extra JSON fields must fail schema validation (HTTP 422) before agent runs
            for field in ("permissions", "granted_permissions", "roles", "execution_context"):
                r_bad = client.post("/api/v1/agent/chat", json={"query": "Show all projects", field: ["db:read"]})
                assert r_bad.status_code == 422
                assert "context" not in captured

            # 2. Forged client headers & query parameters must never elevate permissions
            r_hdr = client.post(
                "/api/v1/agent/chat?permissions=db:read&granted_permissions=db:read",
                json={"query": "Show all projects"},
                headers={
                    "X-Permissions": "db:read,documents:read",
                    "X-Granted-Permissions": "db:read",
                    "X-Roles": "admin",
                    "Authorization": "Bearer forged-demo-token",
                },
            )
            assert r_hdr.status_code == 200
            body = r_hdr.json()
            assert body["status"] == "denied"
            assert captured["context"].granted_permissions == frozenset()

        # In development demo mode, permissions stay strictly capped to server-side AGENT_DEMO_PERMISSIONS
        dev_settings = Settings(
            _env_file=None,
            app_env="development",
            agent_demo_permissions=["db:read"],
            agent_granted_permissions=[],
        )
        dev_app = create_app(settings=dev_settings)
        with TestClient(dev_app) as client:
            captured_dev = _attach_agent(
                dev_app,
                dev_settings,
                IntentName.SEARCH_DOCUMENTS,
                IntentEntities(policy_topic="leave policy"),
            )
            r_dev = client.post(
                "/api/v1/agent/chat",
                json={"query": "Search leave policy"},
                headers={"X-Granted-Permissions": "documents:read,db:read"},
            )
            assert r_dev.status_code == 200
            assert r_dev.json()["status"] == "denied"
            assert captured_dev["context"].granted_permissions == frozenset({"db:read"})

    def test_pluggable_execution_context_resolver_and_intent_isolation(self) -> None:
        settings = Settings(
            _env_file=None,
            app_env="production",
            allow_synthetic_providers_in_production=True,
            agent_granted_permissions=[],
        )
        app = create_app(settings=settings)

        async def _custom_resolver(request: Request, cfg: Settings) -> ExecutionContext:
            del cfg
            return ExecutionContext(
                request_id=request.headers.get("x-request-id", "custom-req"),
                granted_permissions=frozenset({"db:read"}),
            )

        with TestClient(app) as client:
            app.state.execution_context_resolver = _custom_resolver
            captured = _attach_agent(app, settings, IntentName.GET_PROJECTS)
            resp = client.post(
                "/api/v1/agent/chat",
                json={"query": "Show all projects"},
                headers={"X-Request-ID": "req-pluggable-1"},
            )
            assert resp.status_code == 200
            assert resp.json()["status"] == "completed"
            assert captured["context"].granted_permissions == frozenset({"db:read"})
            assert captured["context"].request_id == "req-pluggable-1"

            # dependency_overrides[get_request_execution_context] also works directly
            app.dependency_overrides[get_request_execution_context] = lambda: ExecutionContext(
                request_id="req-override-2",
                granted_permissions=frozenset(),
            )
            resp_denied = client.post("/api/v1/agent/chat", json={"query": "Show all projects"})
            assert resp_denied.status_code == 200
            assert resp_denied.json()["status"] == "denied"

            # Intent detection remains unprivileged regardless of configured permissions
            r_intent = client.post("/api/v1/intent/detect", json={"query": "Show all projects"})
            assert r_intent.status_code == 200
            assert r_intent.json()["intent"] == "get_projects"


class TestDisabledApiIntegrationHandling:
    def test_mcp_enabled_without_api_disables_api_skill_cleanly(self) -> None:
        settings = Settings(
            _env_file=None,
            app_env="development",
            mcp_enabled=True,
            mcp_api_enabled=False,
            mcp_database_url=SecretStr(
                "postgresql://intent_readonly:DemoPass1234@ep-demo-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
            ),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
            gemini_api_key=SecretStr("AIzaFakeDemoKeyForTesting1234567890"),
            agent_demo_permissions=["db:read", "api:read", "documents:read", "business:execute"],
        )
        app = create_app(settings=settings, mcp_client_factory=_fake_mcp_client)
        with TestClient(app) as client:
            _attach_agent(
                app,
                settings,
                IntentName.GET_CUSTOMER_ACTIVITY,
                IntentEntities(customer_name="Acme Corp"),
                mcp_manager=app.state.mcp_client_manager,
            )

            skills_resp = client.get("/api/v1/agent/skills")
            assert skills_resp.status_code == 200
            skills_by_name = {item["name"]: item for item in skills_resp.json()}
            assert skills_by_name["api"]["enabled"] is False
            assert skills_by_name["database"]["enabled"] is True
            assert skills_by_name["document"]["enabled"] is True

            chat_resp = client.post(
                "/api/v1/agent/chat",
                json={"query": "Show recent customer activity for Acme Corp"},
            )
            assert chat_resp.status_code == 200
            body = chat_resp.json()
            assert body["status"] == "unavailable"
            assert body["selected_skills"] == []
            assert body["execution_trace"]["overall_status"] == "unavailable"
            assert body["execution_trace"]["steps"] == []


class TestTrustedProxyHstsParity:
    def test_global_500_handler_respects_trusted_proxy_ips_for_hsts(self) -> None:
        import asyncio

        settings = Settings(
            _env_file=None,
            app_env="production",
            allow_synthetic_providers_in_production=True,
            https_enforced=False,
            trusted_proxy_ips=["172.18.0.0/16"],
        )
        app = create_app(settings=settings)
        handler = app.exception_handlers[Exception]

        async def _call_handler(client_ip: str, forwarded_proto: str | None) -> Any:
            headers = []
            if forwarded_proto is not None:
                headers.append((b"x-forwarded-proto", forwarded_proto.encode("ascii")))
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/v1/agent/chat",
                "raw_path": b"/api/v1/agent/chat",
                "query_string": b"",
                "headers": headers,
                "client": (client_ip, 44321),
                "server": ("testserver", 80),
            }
            req = Request(scope)
            return await handler(req, RuntimeError("unexpected top-level error"))

        # Untrusted IP spoofing X-Forwarded-Proto: https -> NO HSTS header
        untrusted_resp = asyncio.run(_call_handler("198.51.100.50", "https"))
        assert untrusted_resp.status_code == 500
        assert "strict-transport-security" not in {k.lower() for k in untrusted_resp.headers}

        # Trusted proxy IP with X-Forwarded-Proto: https -> emits HSTS header
        trusted_resp = asyncio.run(_call_handler("172.18.0.5", "https"))
        assert trusted_resp.status_code == 500
        assert trusted_resp.headers.get("strict-transport-security") == "max-age=31536000"


class TestPackagingAndDemoEnvHygiene:
    def test_dependency_files_are_separated_and_pinned(self) -> None:
        prod_lines = [
            line.strip()
            for line in (_BACKEND_DIR / "requirements-prod.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        dev_text = (_BACKEND_DIR / "requirements-dev.txt").read_text(encoding="utf-8")
        req_text = (_BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8")

        assert any(line.startswith("fastapi==") for line in prod_lines)
        assert any(line.startswith("uvicorn[standard]==") for line in prod_lines)
        assert any(line.startswith("mcp==") for line in prod_lines)
        for line in prod_lines:
            assert "==" in line, f"Expected exact pin in requirements-prod.txt: {line}"
            assert not line.lower().startswith("pytest"), f"Test dependency leaked into prod: {line}"
            assert not line.lower().startswith("iniconfig")
            assert not line.lower().startswith("pluggy")

        # Windows-only packages must carry sys_platform marker so Linux containers install cleanly
        # (tzdata is now required cross-platform by pandas==3.1.2)
        for win_pkg in ("pywin32==", "colorama=="):
            matching = [line for line in prod_lines if line.startswith(win_pkg)]
            assert matching and all('sys_platform == "win32"' in line for line in matching)
        assert any(line == "tzdata==2026.6" for line in prod_lines)

        assert "-r requirements-prod.txt" in dev_text
        assert "pytest==" in dev_text
        assert "-r requirements-dev.txt" in req_text

    def test_demo_env_example_contains_no_real_secrets_or_admin_dsn(self) -> None:
        demo_env = (_BACKEND_DIR / ".env.demo.example").read_text(encoding="utf-8")
        assert 'GEMINI_API_KEY=""' in demo_env
        assert 'MCP_DATABASE_URL=""' in demo_env
        assert 'MCP_API_AUTH_TOKEN=""' in demo_env
        assert "SKILLS_DISABLED=[\"api\"]" in demo_env
        for line in demo_env.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            assert not stripped.upper().startswith("NEON_ADMIN_DATABASE_URL=")
