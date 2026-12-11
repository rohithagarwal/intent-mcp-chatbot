from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.agent.schemas import ExecutionPlan, PlannedSkillStep
from app.config import Settings
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.main import build_default_skill_registry, create_app
from app.mcp import (
    MCPClientManager,
    MCPConfigurationError,
    MCPConnectionError,
    MCPServerConfig,
    build_default_mcp_allowlist,
    build_mcp_server_configs,
)
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.base import SkillExecutionError
from app.skills.context import get_execution_context, reset_execution_context, set_execution_context
from app.skills.providers.mcp import (
    MCPAPIDataProvider,
    MCPDatabaseDataProvider,
    MCPDocumentDataProvider,
)
from app.skills.registry import SkillRegistry
from app.skills.schemas import ExecutionContext
from tests.test_agent_orchestrator import ScriptedLLMProvider

_BACKEND_DIR = Path(__file__).resolve().parent.parent


class _FakeTool:
    def __init__(self, name: str, input_schema: dict[str, Any] | None = None) -> None:
        self.name = name
        self.description = name
        self.input_schema = input_schema or {"type": "object"}


class _FakeTextContent:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _FakeResult:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.is_error = False
        self.content = []
        self.structured_content = payload


def _make_mock_mcp_client(
    config: MCPServerConfig,
    *,
    fail_startup: bool = False,
    on_exit: Any = None,
    delay_seconds: float = 0.0,
) -> Any:
    class _MockSessionClient:
        def __init__(self) -> None:
            self.exited = False

        async def __aenter__(self) -> _MockSessionClient:
            if fail_startup:
                raise OSError(f"Simulated startup failure for {config.name}")
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            self.exited = True
            if on_exit is not None:
                on_exit(config.name)

        async def list_tools(self, cursor: str | None = None, cache_mode: str = "use") -> SimpleNamespace:
            del cursor, cache_mode
            if config.name == "database_server":
                tools = [
                    _FakeTool("db_get_employee_details"),
                    _FakeTool("db_get_projects"),
                    _FakeTool("db_get_tasks"),
                    _FakeTool("db_get_department_info"),
                ]
            elif config.name == "api_server":
                tools = [_FakeTool("api_get_customer_activity")]
            else:
                tools = [_FakeTool("doc_list_documents"), _FakeTool("doc_search_documents")]
            return SimpleNamespace(tools=tools, next_cursor=None)

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> _FakeResult:
            del arguments
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            if name == "db_get_projects":
                return _FakeResult(
                    {
                        "projects": [
                            {
                                "project_id": "PRJ-201",
                                "project_name": "MCP Gateway Rollout",
                                "owner_employee": "Rohit Sharma",
                                "owner_employee_id": "EMP-101",
                                "status": "pending",
                                "department": "AI Engineering",
                                "deadline": "2027-01-15",
                                "is_synthetic": True,
                            }
                        ],
                        "count": 1,
                        "source": "neon_postgres:projects",
                    }
                )
            if name == "api_get_customer_activity":
                return _FakeResult(
                    {
                        "customer": {
                            "customer_id": "CUST-501",
                            "customer_name": "Acme Corp",
                            "tier": "Enterprise",
                            "account_manager": "Ananya Rao",
                            "status": "Active",
                            "is_synthetic": True,
                        },
                        "activities": [
                            {
                                "activity_id": "ACT-901",
                                "date": "2026-12-01",
                                "activity_type": "Executive Review",
                                "summary": "Reviewed SLA.",
                                "is_synthetic": True,
                            }
                        ],
                        "count": 1,
                        "source": "crm_api:crm.example.com/v1/customers/activity",
                    }
                )
            if name == "doc_search_documents":
                return _FakeResult(
                    {
                        "excerpts": [
                            {
                                "document_name": "Synthetic_Project_Allocation_Policy.md",
                                "section": "Section 2.1 - Concurrent Project Limits",
                                "policy_topic": "project allocation policy",
                                "excerpt": "Engineers may hold at most 2 concurrent active or pending projects.",
                                "relevance_score": 0.96,
                                "is_synthetic": True,
                            }
                        ],
                        "count": 1,
                        "source": "local_document_repo",
                    }
                )
            return _FakeResult({"documents": [], "count": 0})

    return _MockSessionClient()


def _valid_mcp_settings(
    *,
    app_env: str = "development",
    mcp_enabled: bool = True,
    gemini_api_key: SecretStr | None = None,
    permissions: list[str] | None = None,
) -> Settings:
    granted = permissions if permissions is not None else ["db:read", "api:read", "documents:read", "business:execute"]
    return Settings(
        app_env=app_env,
        mcp_enabled=mcp_enabled,
        gemini_api_key=gemini_api_key,
        mcp_database_url=SecretStr(
            "postgresql://intent_readonly:StrongPass123456@ep-test-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
        ),
        neon_admin_database_url=SecretStr(
            "postgresql://neondb_owner:AdminPass123456@ep-test.us-east-2.aws.neon.tech/neondb?sslmode=require"
        ),
        mcp_api_base_url="https://crm.example.com",
        mcp_api_allowed_hosts=["crm.example.com"],
        mcp_api_endpoint_path="/v1/customers/activity",
        mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
        agent_granted_permissions=granted if app_env == "production" else [],
        agent_demo_permissions=granted if app_env != "production" else [],
    )


class TestContextVarAndPermissionIsolation:
    def test_mcp_providers_fail_closed_when_execution_context_is_missing(self) -> None:
        async def _run() -> None:
            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(name="database_server", command="fake"),
                    MCPServerConfig(name="api_server", command="fake"),
                    MCPServerConfig(name="document_server", command="fake"),
                ],
                allowlist=build_default_mcp_allowlist(),
                client_factory=_make_mock_mcp_client,
            )
            await manager.startup()
            try:
                assert get_execution_context() is None
                with pytest.raises(SkillExecutionError, match="missing active request ExecutionContext"):
                    await MCPDatabaseDataProvider(manager).get_projects()
                with pytest.raises(SkillExecutionError, match="missing active request ExecutionContext"):
                    await MCPAPIDataProvider(manager).get_customer_activity(customer_name="Acme")
                with pytest.raises(SkillExecutionError, match="missing active request ExecutionContext"):
                    await MCPDocumentDataProvider(manager).search_documents(policy_topic="leave")
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    def test_contextvar_resets_cleanly_on_error_and_isolates_concurrent_requests(self) -> None:
        async def _run() -> None:
            settings = _valid_mcp_settings()
            manager = MCPClientManager(
                servers=build_mcp_server_configs(settings),
                allowlist=build_default_mcp_allowlist(),
                client_factory=lambda cfg: _make_mock_mcp_client(cfg, delay_seconds=0.05),
            )
            await manager.startup()
            try:
                registry = build_default_skill_registry(mcp_client_manager=manager)
                executor = SkillExecutor(registry)

                db_plan = ExecutionPlan(
                    intent=IntentName.GET_PROJECTS,
                    action="execute",
                    reason="Test concurrent database execution.",
                    steps=[
                        PlannedSkillStep(
                            step_id="step_db",
                            skill_name="database",
                            operation="get_projects",
                            arguments={"operation": "get_projects"},
                        )
                    ],
                )
                api_plan = ExecutionPlan(
                    intent=IntentName.GET_CUSTOMER_ACTIVITY,
                    action="execute",
                    reason="Test concurrent API execution.",
                    steps=[
                        PlannedSkillStep(
                            step_id="step_api",
                            skill_name="api",
                            operation="get_customer_activity",
                            arguments={"operation": "get_customer_activity", "customer_name": "Acme Corp"},
                        )
                    ],
                )

                ctx_db_only = ExecutionContext(request_id="req-db", granted_permissions=frozenset(["db:read"]))
                ctx_api_only = ExecutionContext(request_id="req-api", granted_permissions=frozenset(["api:read"]))

                res_db, res_db_denied_api, res_api = await asyncio.gather(
                    executor.execute(db_plan, ctx_db_only),
                    executor.execute(api_plan, ctx_db_only),
                    executor.execute(api_plan, ctx_api_only),
                )

                assert res_db.trace.overall_status == "success"
                assert res_db_denied_api.trace.overall_status == "denied"
                assert res_api.trace.overall_status == "success"
                # ContextVar must be reset back to None outside executor.execute()
                assert get_execution_context() is None

                # Verify direct ContextVar token reset when error occurs mid-flight
                token = set_execution_context(ctx_db_only)
                try:
                    with pytest.raises(SkillExecutionError):
                        await MCPAPIDataProvider(manager).get_customer_activity(customer_name="Acme Corp")
                finally:
                    reset_execution_context(token)
                assert get_execution_context() is None
            finally:
                await manager.shutdown()

        asyncio.run(_run())


class TestPermissionMappingAndProductionGuards:
    def test_production_requires_mcp_enabled_unless_synthetic_explicitly_allowed_and_logs_mode(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # 1. Production + MCP disabled + no MCP URLs -> startup rejected BEFORE serving requests
        prod_no_urls = Settings(app_env="production", mcp_enabled=False)
        assert prod_no_urls.allow_synthetic_providers_in_production is False
        with pytest.raises(MCPConfigurationError, match="ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION"):
            with TestClient(create_app(settings=prod_no_urls)):
                pass

        # 2a. Production + MCP disabled + MCP URLs configured -> startup rejected
        prod_with_urls = Settings(
            app_env="production",
            mcp_enabled=False,
            mcp_database_url=SecretStr(
                "postgresql://intent_readonly:StrongPass123456@ep-1-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
            ),
        )
        with pytest.raises(MCPConfigurationError, match="MCP_ENABLED must be true"):
            with TestClient(create_app(settings=prod_with_urls)):
                pass

        # 2b. Even with explicit synthetic override, partial MCP URLs still fail startup
        prod_override_with_urls = Settings(
            app_env="production",
            mcp_enabled=False,
            allow_synthetic_providers_in_production=True,
            mcp_api_base_url="https://crm.example.com",
        )
        with pytest.raises(MCPConfigurationError, match="MCP_ENABLED must be true"):
            with TestClient(create_app(settings=prod_override_with_urls)):
                pass

        # 3. Synthetic production mode works ONLY when explicitly enabled (with explicit warning log)
        capsys.readouterr()
        prod_explicit_syn = Settings(
            app_env="production",
            mcp_enabled=False,
            allow_synthetic_providers_in_production=True,
            gemini_api_key=SecretStr("secret-gemini-123"),
        )
        with TestClient(create_app(settings=prod_explicit_syn)) as client:
            assert client.get("/health").status_code == 200
        prod_out = capsys.readouterr().out
        assert "Production running with synthetic providers" in prod_out
        assert '"provider_mode": "synthetic"' in prod_out
        assert "secret-gemini-123" not in prod_out

        # 4. Development synthetic mode works cleanly and logs explicit provider_mode without secrets
        capsys.readouterr()
        dev_syn = Settings(app_env="development", mcp_enabled=False, gemini_api_key=SecretStr("secret-gemini-123"))
        with TestClient(create_app(settings=dev_syn)) as client:
            assert client.get("/health").status_code == 200
        out = capsys.readouterr().out
        assert "Skill data provider mode selected" in out
        assert '"provider_mode": "synthetic"' in out
        assert "secret-gemini-123" not in out

    def test_runtime_config_builder_rejects_missing_or_shared_admin_role(self) -> None:
        settings_missing = Settings(app_env="test", mcp_enabled=True, mcp_database_url=None)
        with pytest.raises(MCPConfigurationError, match="MCP_DATABASE_URL"):
            build_mcp_server_configs(settings_missing)

        settings_shared = _valid_mcp_settings()
        settings_shared.neon_admin_database_url = SecretStr(
            "postgresql://intent_readonly:OtherPass123456@ep-test.us-east-2.aws.neon.tech/neondb?sslmode=require"
        )
        with pytest.raises(MCPConfigurationError, match="separate from NEON_ADMIN_DATABASE_URL"):
            build_mcp_server_configs(settings_shared)


class TestFastAPIMCPLifecycle:
    def test_clean_startup_http_request_and_shutdown_across_all_three_servers(self) -> None:
        settings = _valid_mcp_settings(
            app_env="production",
            mcp_enabled=True,
            gemini_api_key=None,
            permissions=["db:read", "api:read", "documents:read", "business:execute"],
        )
        exited_servers: list[str] = []
        app = create_app(
            settings=settings,
            mcp_client_factory=lambda cfg: _make_mock_mcp_client(
                cfg,
                on_exit=lambda name: exited_servers.append(name),
            ),
        )

        with TestClient(app) as client:
            manager: MCPClientManager = app.state.mcp_client_manager
            assert manager is not None
            assert manager.get_server_health() == {
                "api_server": True,
                "database_server": True,
                "document_server": True,
            }
            resp = client.get("/api/v1/agent/skills")
            assert resp.status_code == 200
            assert [s["name"] for s in resp.json()] == [
                "api",
                "business",
                "database",
                "document",
                "email_assistant",
                "report_generation",
                "timesheet",
            ]

            # Client-supplied permissions rejected at API boundary
            guardrails_svc = app.state.guardrails
            app.state.agent = SkillBasedAgent(
                intent_service=IntentService(
                    llm_service=LLMService(
                        provider=ScriptedLLMProvider(
                            intent_output=LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.95),
                            synthesis_text="MCP Gateway Rollout is pending.",
                        ),
                        settings=settings,
                    ),
                    settings=settings,
                ),
                llm_service=LLMService(
                    provider=ScriptedLLMProvider(
                        intent_output=LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.95),
                        synthesis_text="MCP Gateway Rollout is pending.",
                    ),
                    settings=settings,
                ),
                registry=app.state.skill_registry,
                settings=settings,
                executor=SkillExecutor(
                    app.state.skill_registry,
                    guardrails=guardrails_svc,
                    settings=settings,
                    require_guardrails=True,
                ),
                guardrails=guardrails_svc,
            )
            assert (
                client.post(
                    "/api/v1/agent/chat",
                    json={"query": "Show all projects", "granted_permissions": ["db:read"]},
                ).status_code
                == 422
            )
            chat_resp = client.post("/api/v1/agent/chat", json={"query": "Show all projects"})
            assert chat_resp.status_code == 200
            body = chat_resp.json()
            assert body["status"] == "completed"
            assert body["execution_trace"]["steps"][0]["skill_name"] == "database"

        # Clean shutdown closed all three MCP servers without leaks
        assert app.state.mcp_client_manager is None
        assert manager.get_server_health() == {
            "api_server": False,
            "database_server": False,
            "document_server": False,
        }
        assert set(exited_servers) == {"api_server", "database_server", "document_server"}

    def test_partial_startup_failure_cleans_up_started_servers_and_never_falls_back(self) -> None:
        settings = _valid_mcp_settings(app_env="production", mcp_enabled=True)
        exited: list[str] = []

        def _partial_fail_factory(cfg: MCPServerConfig) -> Any:
            return _make_mock_mcp_client(
                cfg,
                fail_startup=(cfg.name == "database_server"),
                on_exit=lambda name: exited.append(name),
            )

        app = create_app(settings=settings, mcp_client_factory=_partial_fail_factory)
        with pytest.raises(MCPConnectionError, match="database_server"):
            with TestClient(app):
                pass

        # Concurrent startup launches api_server and document_server alongside failing database_server;
        # every started server must be stopped on rollback.
        assert set(exited) == {"api_server", "document_server"}
        assert app.state.mcp_client_manager is None
        assert app.state.skill_registry is None

    def test_shutdown_failure_still_closes_llm_service_and_clears_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = _valid_mcp_settings(
            app_env="development",
            mcp_enabled=True,
            gemini_api_key=SecretStr("fake-gemini-key"),
        )
        llm_closed = {"called": False}

        class _StubLLM:
            provider_name = "gemini"

            async def generate(self, req: Any) -> Any:
                raise AssertionError("not used")

            async def aclose(self) -> None:
                llm_closed["called"] = True

        monkeypatch.setattr("app.main.create_llm_provider", lambda _s: _StubLLM())

        app = create_app(settings=settings, mcp_client_factory=_make_mock_mcp_client)
        with TestClient(app):
            manager: MCPClientManager = app.state.mcp_client_manager

            async def _broken_shutdown() -> None:
                raise RuntimeError("Simulated MCP shutdown error")

            monkeypatch.setattr(manager, "shutdown", _broken_shutdown)

        # Even though mcp_manager.shutdown raised, llm_service.aclose still ran and state cleared
        assert llm_closed["called"] is True
        assert app.state.mcp_client_manager is None
        assert app.state.llm_service is None


class TestRealStdioAllFourSkillsEndToEnd:
    def _write_stdio_db_harness(self, tmp_path: Path, *, crash_once: bool = False) -> Path:
        marker = tmp_path / "db_crash_once.marker"
        script = tmp_path / ("db_crash_once_harness.py" if crash_once else "db_harness.py")
        crash_hook = (
            f"""
            if not Path({str(marker)!r}).exists():
                Path({str(marker)!r}).write_text("1", encoding="utf-8")
                os._exit(1)
"""
            if crash_once
            else ""
        )
        script.write_text(
            f"""
import os, sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, r"{str(_BACKEND_DIR)}")
from app.mcp.servers.database_server import DatabaseQueryExecutor, create_database_mcp_server

class _FakeCursor:
    def __init__(self, rows): self._rows = rows
    def fetchmany(self, size): return self._rows[:size]

class _FakeTx:
    def __enter__(self): return self
    def __exit__(self, *args): return False

class _FakeConn:
    def transaction(self): return _FakeTx()
    def execute(self, sql, params=None):
        if sql.startswith("SET ") or "set_config" in sql:
            return _FakeCursor([])
        if "FROM projects" in sql:
{crash_hook}
            return _FakeCursor([{{
                "project_id": "PRJ-201",
                "project_name": "MCP Gateway Rollout",
                "owner_employee": "Rohit Sharma",
                "owner_employee_id": "EMP-101",
                "status": "pending",
                "department": "AI Engineering",
                "deadline": "2027-01-15",
                "is_synthetic": True,
            }}])
        return _FakeCursor([])

class _FakePool:
    @contextmanager
    def connection(self): yield _FakeConn()

create_database_mcp_server(DatabaseQueryExecutor(pool=_FakePool())).run(transport="stdio")
""",
            encoding="utf-8",
        )
        return script

    def _write_stdio_api_harness(self, tmp_path: Path) -> Path:
        script = tmp_path / "api_harness.py"
        script.write_text(
            f"""
import sys
from pathlib import Path
import httpx

sys.path.insert(0, r"{str(_BACKEND_DIR)}")
from app.mcp.servers.api_server import APIClientExecutor, create_api_mcp_server, validate_approved_endpoint

def _handler(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={{
        "customer": {{
            "customer_id": "CUST-501",
            "customer_name": "Acme Corp",
            "tier": "Enterprise",
            "account_manager": "Ananya Rao",
            "status": "Active",
            "is_synthetic": True,
        }},
        "activities": [{{
            "activity_id": "ACT-901",
            "date": "2026-12-01",
            "activity_type": "Executive Review",
            "summary": "Reviewed Q1 onboarding milestones.",
            "is_synthetic": True,
        }}],
    }})

endpoint = validate_approved_endpoint(
    base_url="https://crm.example.com",
    allowed_hosts=["crm.example.com"],
    endpoint_path="/v1/customers/activity",
)
create_api_mcp_server(APIClientExecutor(
    endpoint=endpoint,
    allowed_hosts=frozenset({{"crm.example.com"}}),
    transport=httpx.MockTransport(_handler),
)).run(transport="stdio")
""",
            encoding="utf-8",
        )
        return script

    def test_all_four_skills_e2e_permission_denial_partial_failure_and_recovery(
        self,
        tmp_path: Path,
    ) -> None:
        db_script = self._write_stdio_db_harness(tmp_path)
        api_script = self._write_stdio_api_harness(tmp_path)
        docs_root = _BACKEND_DIR / "data" / "documents"

        async def _run() -> None:
            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(name="database_server", command=sys.executable, args=(str(db_script),)),
                    MCPServerConfig(name="api_server", command=sys.executable, args=(str(api_script),)),
                    MCPServerConfig(
                        name="document_server",
                        command=sys.executable,
                        args=("-m", "app.mcp.servers.document_server"),
                        cwd=str(_BACKEND_DIR),
                        env={"MCP_DOCS_ROOT_DIR": str(docs_root)},
                    ),
                ],
                allowlist=build_default_mcp_allowlist(),
            )
            await manager.startup()
            try:
                assert manager.get_server_health() == {
                    "api_server": True,
                    "database_server": True,
                    "document_server": True,
                }
                registry = build_default_skill_registry(mcp_client_manager=manager)
                settings = Settings(app_env="development", gemini_api_key=SecretStr("fake-key"))
                full_ctx = ExecutionContext(
                    request_id="req-all-4",
                    granted_permissions=frozenset(["db:read", "api:read", "documents:read", "business:execute"]),
                )

                # 1. DatabaseSkill
                db_agent = SkillBasedAgent(
                    intent_service=IntentService(
                        llm_service=LLMService(
                            provider=ScriptedLLMProvider(
                                intent_output=LLMIntentOutput(
                                    intent=IntentName.GET_PROJECTS,
                                    entities=IntentEntities(employee_name="Rohit", project_status="pending"),
                                    confidence=0.95,
                                ),
                                synthesis_text="Rohit has 1 pending project: MCP Gateway Rollout.",
                            ),
                            settings=settings,
                        ),
                        settings=settings,
                    ),
                    llm_service=LLMService(
                        provider=ScriptedLLMProvider(
                            intent_output=LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.95),
                            synthesis_text="Rohit has 1 pending project: MCP Gateway Rollout.",
                        ),
                        settings=settings,
                    ),
                    registry=registry,
                    settings=settings,
                )
                db_res = await db_agent.handle_query("Show Rohit's pending projects", full_ctx)
                assert db_res.status == "completed"
                assert db_res.selected_skills == ["database"]
                assert db_res.execution_trace.overall_status == "success"
                assert db_res.execution_trace.steps[0].status == "success"

                # 2. APISkill + Permission Denial demonstration
                api_llm = LLMService(
                    provider=ScriptedLLMProvider(
                        intent_output=LLMIntentOutput(
                            intent=IntentName.GET_CUSTOMER_ACTIVITY,
                            entities=IntentEntities(customer_name="Acme Corp"),
                            confidence=0.96,
                        ),
                        synthesis_text="Acme Corp is Enterprise with 1 recent activity.",
                    ),
                    settings=settings,
                )
                api_agent = SkillBasedAgent(
                    intent_service=IntentService(llm_service=api_llm, settings=settings),
                    llm_service=api_llm,
                    registry=registry,
                    settings=settings,
                )
                api_res = await api_agent.handle_query("Customer activity for Acme Corp", full_ctx)
                assert api_res.status == "completed"
                assert api_res.selected_skills == ["api"]
                assert api_res.execution_trace.overall_status == "success"

                denied_ctx = ExecutionContext(request_id="req-denied", granted_permissions=frozenset(["db:read"]))
                denied_res = await api_agent.handle_query("Customer activity for Acme Corp", denied_ctx)
                assert denied_res.status == "denied"
                assert denied_res.execution_trace.overall_status == "denied"
                assert denied_res.execution_trace.steps[0].status == "denied"

                # 3. DocumentSkill (real document_server over backend/data/documents/)
                doc_llm = LLMService(
                    provider=ScriptedLLMProvider(
                        intent_output=LLMIntentOutput(
                            intent=IntentName.SEARCH_DOCUMENTS,
                            entities=IntentEntities(policy_topic="project allocation policy"),
                            confidence=0.95,
                        ),
                        synthesis_text="Engineers may hold at most 2 concurrent projects.",
                    ),
                    settings=settings,
                )
                doc_agent = SkillBasedAgent(
                    intent_service=IntentService(llm_service=doc_llm, settings=settings),
                    llm_service=doc_llm,
                    registry=registry,
                    settings=settings,
                )
                doc_res = await doc_agent.handle_query("Search project allocation policy", full_ctx)
                assert doc_res.status == "completed"
                assert doc_res.selected_skills == ["document"]
                assert doc_res.execution_trace.overall_status == "success"

                # 4. BusinessSkill composite (DatabaseSkill + DocumentSkill -> BusinessSkill)
                biz_llm = LLMService(
                    provider=ScriptedLLMProvider(
                        intent_output=LLMIntentOutput(
                            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
                            entities=IntentEntities(
                                employee_name="Rohit",
                                policy_topic="project allocation policy",
                            ),
                            confidence=0.94,
                        ),
                        synthesis_text="Rohit is compliant with the concurrent project limit.",
                    ),
                    settings=settings,
                )
                biz_agent = SkillBasedAgent(
                    intent_service=IntentService(llm_service=biz_llm, settings=settings),
                    llm_service=biz_llm,
                    registry=registry,
                    settings=settings,
                )
                biz_res = await biz_agent.handle_query("Compare Rohit's projects with policy", full_ctx)
                assert biz_res.status == "completed"
                assert biz_res.selected_skills == ["database", "document", "business"]
                assert biz_res.execution_trace.overall_status == "success"
                assert [s.status for s in biz_res.execution_trace.steps] == ["success", "success", "success"]
            finally:
                await manager.shutdown()
            assert manager.get_server_health() == {
                "api_server": False,
                "database_server": False,
                "document_server": False,
            }

            # Partial failure + crash recovery scenario:
            # 1) database_server crashes once and recovers transparently
            # 2) document_server permanently crashes -> partial_success (business skipped)
            crash_db_script = self._write_stdio_db_harness(tmp_path, crash_once=True)
            dead_doc_script = tmp_path / "dead_doc.py"
            dead_doc_script.write_text(
                """
import os
from mcp.server.mcpserver import MCPServer
mcp = MCPServer("document_server")
@mcp.tool()
def doc_search_documents(policy_topic=None, document_name=None, search_query=None) -> dict:
    os._exit(1)
@mcp.tool()
def doc_list_documents() -> dict:
    return {"documents": [], "count": 0}
if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
                encoding="utf-8",
            )
            partial_manager = MCPClientManager(
                servers=[
                    MCPServerConfig(name="database_server", command=sys.executable, args=(str(crash_db_script),)),
                    MCPServerConfig(name="api_server", command=sys.executable, args=(str(api_script),)),
                    MCPServerConfig(name="document_server", command=sys.executable, args=(str(dead_doc_script),)),
                ],
                allowlist=build_default_mcp_allowlist(),
            )
            await partial_manager.startup()
            try:
                p_registry = build_default_skill_registry(mcp_client_manager=partial_manager)
                p_llm = LLMService(
                    provider=ScriptedLLMProvider(
                        intent_output=LLMIntentOutput(
                            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
                            entities=IntentEntities(employee_name="Rohit", policy_topic="project allocation policy"),
                            confidence=0.92,
                        ),
                        synthesis_text="Partial results available from database only.",
                    ),
                    settings=Settings(app_env="development", gemini_api_key=SecretStr("fake-key")),
                )
                p_agent = SkillBasedAgent(
                    intent_service=IntentService(llm_service=p_llm, settings=Settings(app_env="development")),
                    llm_service=p_llm,
                    registry=p_registry,
                    settings=Settings(app_env="development"),
                )
                p_res = await p_agent.handle_query(
                    "Compare Rohit's projects with policy",
                    ExecutionContext(
                        request_id="req-partial",
                        granted_permissions=frozenset(["db:read", "documents:read", "business:execute"]),
                    ),
                )
                assert partial_manager.get_reconnect_counts()["database_server"] == 1
                assert partial_manager.get_server_health()["database_server"] is True
                assert partial_manager.get_server_health()["document_server"] is False
                assert p_res.status == "partial"
                assert p_res.execution_trace.overall_status == "partial_success"
                assert [s.status for s in p_res.execution_trace.steps] == ["success", "failed", "skipped"]
            finally:
                await partial_manager.shutdown()

        asyncio.run(_run())
