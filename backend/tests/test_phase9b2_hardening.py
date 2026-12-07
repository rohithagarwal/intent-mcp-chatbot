"""Phase 9B Stage 9B-2 tests: MCP timeouts, optional CRM, concurrency, pool recovery, readiness."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import SecretStr, ValidationError

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.config import Settings
from app.intent.schemas import IntentName, LLMIntentOutput
from app.llm.exceptions import LLMConfigurationError
from app.main import create_app
from app.mcp import (
    MCPClientManager,
    MCPConfigurationError,
    MCPConnectionError,
    MCPServerConfig,
    build_default_mcp_allowlist,
    build_mcp_server_configs,
)
from app.mcp.servers.database_server import DatabaseQueryExecutor, create_database_mcp_server
from app.mcp.servers.document_server import (
    DocumentRepositoryExecutor,
    build_document_executor_from_env,
    create_document_mcp_server,
)
from app.retrieval.vector_store import DocumentVectorStoreError, ReadOnlyDocumentVectorRepository
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from tests.test_agent_orchestrator import ScriptedLLMProvider

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_READONLY_DSN = (
    "postgresql://intent_readonly:StrongPass123456@"
    "ep-test-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
)


def _is_pid_alive(pid: int) -> bool:
    """Check whether a child OS process PID is still active."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _make_fake_mcp_client(
    config: MCPServerConfig,
    *,
    startup_delay: float = 0.0,
    fail_startup: bool = False,
    unhealthy_ping: bool = False,
    on_exit: Any = None,
) -> Any:
    class _FakeTool:
        def __init__(self, name: str) -> None:
            self.name = name
            self.description = name
            self.input_schema = {"type": "object"}

    class _FakeSession:
        async def __aenter__(self) -> _FakeSession:
            if startup_delay > 0:
                await asyncio.sleep(startup_delay)
            if fail_startup:
                raise OSError(f"Simulated startup error for {config.name}")
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            if on_exit is not None:
                on_exit(config.name)

        async def list_tools(self, cursor: str | None = None) -> SimpleNamespace:
            del cursor
            by_server = {
                "database_server": [_FakeTool("db_get_projects")],
                "api_server": [_FakeTool("api_get_customer_activity")],
                "document_server": [_FakeTool("doc_list_documents"), _FakeTool("doc_search_documents")],
            }
            return SimpleNamespace(tools=by_server.get(config.name, []), next_cursor=None)

        async def send_ping(self) -> SimpleNamespace:
            if unhealthy_ping:
                raise RuntimeError("ping failed")
            return SimpleNamespace()

    return _FakeSession()


def _attach_scripted_agent(app: Any, settings: Settings) -> None:
    guardrails = app.state.guardrails
    llm_service = LLMService(
        provider=ScriptedLLMProvider(
            intent_output=LLMIntentOutput(intent=IntentName.GET_PROJECTS, confidence=0.95),
            synthesis_text="Ready.",
        ),
        settings=settings,
    )
    app.state.llm_service = llm_service
    app.state.intent_service = IntentService(llm_service=llm_service, settings=settings)
    app.state.agent = SkillBasedAgent(
        intent_service=app.state.intent_service,
        llm_service=llm_service,
        registry=app.state.skill_registry,
        settings=settings,
        executor=SkillExecutor(
            app.state.skill_registry,
            guardrails=guardrails,
            settings=settings,
            require_guardrails=(settings.app_env == "production"),
        ),
        guardrails=guardrails,
    )


class TestConfigurableTimeoutsAndOptionalCRM:
    def test_timeout_defaults_validation_and_propagation(self) -> None:
        default_settings = Settings(_env_file=None)
        assert default_settings.mcp_startup_timeout_seconds == 30.0
        assert default_settings.mcp_tool_timeout_seconds == 20.0
        assert default_settings.mcp_db_acquire_timeout_seconds == 10.0
        assert default_settings.mcp_api_enabled is False

        with pytest.raises(ValidationError):
            Settings(_env_file=None, mcp_startup_timeout_seconds=0.5)
        with pytest.raises(ValidationError):
            Settings(_env_file=None, mcp_startup_timeout_seconds=61.0)
        with pytest.raises(ValidationError):
            Settings(_env_file=None, mcp_tool_timeout_seconds=0.5)
        with pytest.raises(ValidationError):
            Settings(_env_file=None, mcp_tool_timeout_seconds=121.0)

        custom = Settings(
            _env_file=None,
            mcp_enabled=True,
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
            mcp_startup_timeout_seconds=42.0,
            mcp_tool_timeout_seconds=35.0,
            mcp_db_acquire_timeout_seconds=7.5,
        )
        configs = {cfg.name: cfg for cfg in build_mcp_server_configs(custom)}
        assert set(configs.keys()) == {"database_server", "document_server"}
        for cfg in configs.values():
            assert cfg.startup_timeout_seconds == 42.0
            assert cfg.tool_timeout_seconds == 35.0
            assert cfg.shutdown_timeout_seconds == 5.0
        assert configs["database_server"].env["MCP_DB_ACQUIRE_TIMEOUT_SECONDS"].get_secret_value() == "7.5"

    def test_crm_disabled_starts_database_and_document_only(self) -> None:
        settings = Settings(
            _env_file=None,
            mcp_enabled=True,
            mcp_api_enabled=False,
            mcp_api_base_url="https://crm.example.com",
            mcp_api_allowed_hosts=["crm.example.com"],
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
        )
        configs = build_mcp_server_configs(settings)
        assert [c.name for c in configs] == ["database_server", "document_server"]

        async def _run() -> None:
            manager = MCPClientManager(
                servers=configs,
                allowlist=build_default_mcp_allowlist(),
                client_factory=_make_fake_mcp_client,
            )
            await manager.startup()
            try:
                assert manager.get_server_health() == {
                    "database_server": True,
                    "document_server": True,
                }
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    def test_crm_explicitly_enabled_but_misconfigured_fails_loudly(self) -> None:
        missing_url = Settings(
            _env_file=None,
            mcp_enabled=True,
            mcp_api_enabled=True,
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
        )
        with pytest.raises(MCPConfigurationError, match="MCP_API_BASE_URL"):
            build_mcp_server_configs(missing_url)

        missing_hosts = Settings(
            _env_file=None,
            mcp_enabled=True,
            mcp_api_enabled=True,
            mcp_api_base_url="https://crm.example.com",
            mcp_api_allowed_hosts=[],
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
        )
        with pytest.raises(MCPConfigurationError, match="allowlisted API hostname"):
            build_mcp_server_configs(missing_hosts)

        insecure_http = Settings(
            _env_file=None,
            mcp_enabled=True,
            mcp_api_enabled=True,
            mcp_api_base_url="http://crm.example.com",
            mcp_api_allowed_hosts=["crm.example.com"],
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
        )
        with pytest.raises(MCPConfigurationError, match="https://"):
            build_mcp_server_configs(insecure_http)


class TestConcurrentStartupAndSubprocessLifecycle:
    def test_concurrent_mcp_startup_and_bounded_shutdown(self) -> None:
        configs = [
            MCPServerConfig(
                name="api_server",
                command="fake",
                startup_timeout_seconds=30.0,
                shutdown_timeout_seconds=0.3,
            ),
            MCPServerConfig(
                name="database_server",
                command="fake",
                startup_timeout_seconds=30.0,
                shutdown_timeout_seconds=0.3,
            ),
            MCPServerConfig(
                name="document_server",
                command="fake",
                startup_timeout_seconds=30.0,
                shutdown_timeout_seconds=0.3,
            ),
        ]

        async def _run() -> None:
            manager = MCPClientManager(
                servers=configs,
                allowlist=build_default_mcp_allowlist(),
                client_factory=lambda cfg: _make_fake_mcp_client(cfg, startup_delay=0.18),
            )
            t0 = time.perf_counter()
            await manager.startup()
            elapsed = time.perf_counter() - t0
            assert manager.get_server_health() == {
                "api_server": True,
                "database_server": True,
                "document_server": True,
            }
            # Sequential would be >= 0.54s; concurrent completes near ~0.18s.
            assert elapsed < 0.42
            await manager.shutdown()

        asyncio.run(_run())

    def test_partial_startup_failure_stops_started_servers_and_leaves_no_orphans(
        self,
        tmp_path: Path,
    ) -> None:
        pid_file = tmp_path / "healthy_pid.txt"
        healthy_script = tmp_path / "healthy_mcp.py"
        healthy_script.write_text(
            (
                "import os\n"
                "from pathlib import Path\n"
                "from mcp.server.mcpserver import MCPServer\n"
                f"Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "mcp = MCPServer('database_server', log_level='WARNING')\n"
                "@mcp.tool()\n"
                "def db_get_projects() -> dict:\n"
                "    return {'projects': [], 'count': 0}\n"
                "mcp.run(transport='stdio')\n"
            ),
            encoding="utf-8",
        )
        failing_script = tmp_path / "failing_mcp.py"
        failing_script.write_text(
            "import sys\nsys.stderr.write('simulated crash\\n')\nsys.exit(1)\n",
            encoding="utf-8",
        )

        configs = [
            MCPServerConfig(
                name="database_server",
                command=sys.executable,
                args=(str(healthy_script),),
                startup_timeout_seconds=10.0,
                shutdown_timeout_seconds=3.0,
            ),
            MCPServerConfig(
                name="document_server",
                command=sys.executable,
                args=(str(failing_script),),
                startup_timeout_seconds=10.0,
                shutdown_timeout_seconds=3.0,
            ),
        ]

        async def _run() -> None:
            manager = MCPClientManager(
                servers=configs,
                allowlist=build_default_mcp_allowlist(),
            )
            with pytest.raises(MCPConnectionError):
                await manager.startup()

            # Wait briefly for OS process table teardown, then verify zero orphaned PID.
            if pid_file.exists():
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                deadline = time.perf_counter() + 2.0
                while _is_pid_alive(child_pid) and time.perf_counter() < deadline:
                    await asyncio.sleep(0.05)
                assert not _is_pid_alive(child_pid)

        asyncio.run(_run())

    def test_shutdown_uses_bounded_shutdown_timeout_not_startup_timeout(self) -> None:
        class _HungExitSession:
            async def __aenter__(self) -> _HungExitSession:
                return self

            async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                await asyncio.sleep(5.0)

            async def list_tools(self, cursor: str | None = None) -> SimpleNamespace:
                del cursor
                return SimpleNamespace(tools=[], next_cursor=None)

        async def _run() -> None:
            cfg = MCPServerConfig(
                name="database_server",
                command="fake",
                startup_timeout_seconds=30.0,
                shutdown_timeout_seconds=0.15,
            )
            manager = MCPClientManager(
                servers=[cfg],
                allowlist=build_default_mcp_allowlist(),
                client_factory=lambda _c: _HungExitSession(),
            )
            await manager.startup()
            t0 = time.perf_counter()
            await manager.shutdown()
            elapsed = time.perf_counter() - t0
            assert elapsed < 1.5

        asyncio.run(_run())


class TestDocumentServerStartupAndColdImport:
    def test_document_server_lifespan_opens_pool_off_event_loop(self, tmp_path: Path) -> None:
        docs_root = tmp_path / "docs"
        docs_root.mkdir()
        (docs_root / "policy.md").write_text("# Policy\nLeave policy details.\n", encoding="utf-8")

        class _BlockingOpenPool:
            def __init__(self) -> None:
                self.opened = False
                self.closed = False

            def open(self, *, wait: bool = False, timeout: float = 10.0) -> None:
                del wait, timeout
                time.sleep(0.25)
                self.opened = True

            def close(self) -> None:
                self.closed = True

            @contextmanager
            def connection(self) -> Any:
                yield SimpleNamespace()

        fake_pool = _BlockingOpenPool()
        vector_repo = ReadOnlyDocumentVectorRepository(pool=fake_pool)
        executor = DocumentRepositoryExecutor(root_dir=docs_root, vector_repo=vector_repo)
        server = create_document_mcp_server(executor)

        async def _run() -> None:
            heartbeat_ticks = 0
            stop_heartbeat = False

            async def _heartbeat() -> None:
                nonlocal heartbeat_ticks
                while not stop_heartbeat:
                    heartbeat_ticks += 1
                    await asyncio.sleep(0.02)

            hb_task = asyncio.create_task(_heartbeat())
            # Enter server lifespan directly to verify non-blocking asyncio.to_thread(executor.open).
            async with server._lowlevel_server.lifespan(server._lowlevel_server):  # type: ignore[attr-defined]
                assert fake_pool.opened is True
            stop_heartbeat = True
            await hb_task
            assert fake_pool.closed is True
            assert heartbeat_ticks >= 5

        asyncio.run(_run())

    def test_cold_import_defers_gemini_and_document_extractors(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        docs_root = tmp_path / "docs"
        docs_root.mkdir()

        # Verify importing document_server in a fresh Python interpreter avoids google.genai and pypdf.
        import subprocess

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, sys, time; "
                    "t0 = time.perf_counter(); "
                    "import app.mcp.servers.document_server; "
                    "dt = round((time.perf_counter() - t0) * 1000, 1); "
                    "print(json.dumps({"
                    "'import_ms': dt, "
                    "'has_genai': 'google.genai' in sys.modules, "
                    "'has_pypdf': 'pypdf' in sys.modules"
                    "}))"
                ),
            ],
            cwd=str(_BACKEND_DIR),
            capture_output=True,
            text=True,
            check=True,
        )
        metrics = json.loads(proc.stdout.strip().splitlines()[-1])
        assert metrics["has_genai"] is False
        assert metrics["has_pypdf"] is False
        assert metrics["import_ms"] < 4000.0

        # Still fails closed immediately when vector mode is enabled without GEMINI_API_KEY.
        monkeypatch.setenv("MCP_DOCS_ROOT_DIR", str(docs_root))
        monkeypatch.setenv("MCP_DOCS_VECTOR_ENABLED", "true")
        monkeypatch.setenv("MCP_DATABASE_URL", _READONLY_DSN)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("NEON_ADMIN_DATABASE_URL", raising=False)
        with pytest.raises(LLMConfigurationError, match="GEMINI_API_KEY"):
            build_document_executor_from_env()


class TestDatabasePoolRecoveryAndTimeouts:
    def test_pool_configuration_includes_check_idle_lifetime_and_timeout(self) -> None:
        db_exec = DatabaseQueryExecutor(
            dsn=_READONLY_DSN,
            acquire_timeout_seconds=4.5,
        )
        assert isinstance(db_exec._pool, ConnectionPool)
        assert db_exec._pool.timeout == 4.5
        assert db_exec._pool.max_idle == 300.0
        assert db_exec._pool.max_lifetime == 1800.0
        assert db_exec._pool.reconnect_timeout == 15.0
        assert db_exec._pool._check is ConnectionPool.check_connection
        assert db_exec._pool.kwargs.get("prepare_threshold") is None
        assert db_exec._pool.kwargs.get("connect_timeout") == 5

        vec_repo = ReadOnlyDocumentVectorRepository(
            dsn=_READONLY_DSN,
            acquire_timeout_seconds=6.5,
        )
        assert isinstance(vec_repo._pool, ConnectionPool)
        assert vec_repo._pool.timeout == 6.5
        assert vec_repo._pool.max_idle == 300.0
        assert vec_repo._pool.max_lifetime == 1800.0
        assert vec_repo._pool.reconnect_timeout == 15.0
        assert vec_repo._pool._check is ConnectionPool.check_connection

    def test_database_connection_acquisition_timeout_surfaces_cleanly(self) -> None:
        class _ExhaustedPool:
            def __init__(self) -> None:
                self.seen_timeout: float | None = None

            @contextmanager
            def connection(self, timeout: float | None = None) -> Any:
                self.seen_timeout = timeout
                raise PoolTimeout("pool acquisition timed out")
                yield  # pragma: no cover

        exhausted = _ExhaustedPool()
        db_exec = DatabaseQueryExecutor(pool=exhausted, acquire_timeout_seconds=1.25)
        with pytest.raises(RuntimeError, match="PoolTimeout"):
            db_exec.get_employee_details(employee_name="Alice")
        assert exhausted.seen_timeout == 1.25

        vec_exhausted = _ExhaustedPool()
        vec_repo = ReadOnlyDocumentVectorRepository(pool=vec_exhausted, acquire_timeout_seconds=2.5)
        with pytest.raises(DocumentVectorStoreError, match="PoolTimeout"):
            vec_repo.list_documents()
        assert vec_exhausted.seen_timeout == 2.5

    def test_stale_connection_check_discards_broken_conn_and_recovers(self) -> None:
        class _RecoveringPool:
            def __init__(self) -> None:
                self.attempts = 0
                self.discarded_bad = False

            def _check_conn(self, conn: Any) -> None:
                if conn["stale"]:
                    raise psycopg.OperationalError("stale idle server connection")

            @contextmanager
            def connection(self, timeout: float | None = None) -> Any:
                del timeout
                self.attempts += 1
                stale_conn = {"stale": True}
                try:
                    self._check_conn(stale_conn)
                except psycopg.OperationalError:
                    self.discarded_bad = True
                    # Replacement connection succeeds cleanly
                    class _HealthyConn:
                        @contextmanager
                        def transaction(self) -> Any:
                            yield

                        def execute(self, sql: str, params: Any = None) -> Any:
                            del sql, params
                            return SimpleNamespace(fetchmany=lambda _cap: [{"employee_id": "E-1"}])

                    yield _HealthyConn()

        recovering = _RecoveringPool()
        db_exec = DatabaseQueryExecutor(pool=recovering)
        res = db_exec.get_employee_details(employee_id="E-1")
        assert recovering.discarded_bad is True
        assert res["count"] == 1
        assert res["employees"] == [{"employee_id": "E-1"}]


class TestReadinessEndpoint:
    def test_readiness_returns_200_in_synthetic_mode_when_ready(self) -> None:
        settings = Settings(app_env="development", mcp_enabled=False, gemini_api_key=None)
        app = create_app(settings=settings)
        with TestClient(app) as client:
            # Missing LLM / agent -> /health ok, /health/ready 503
            assert client.get("/health").status_code == 200
            r_unready = client.get("/health/ready")
            assert r_unready.status_code == 503
            body_unready = r_unready.json()
            assert body_unready["status"] == "not_ready"
            assert body_unready["checks"]["llm"] == "unavailable"
            assert body_unready["checks"]["mcp"] == "disabled"

            _attach_scripted_agent(app, settings)
            r_ready = client.get("/health/ready")
            assert r_ready.status_code == 200
            body_ready = r_ready.json()
            assert body_ready["status"] == "ready"
            assert body_ready["checks"] == {
                "guardrails": "ok",
                "skill_registry": "ok",
                "llm": "ok",
                "mcp": "disabled",
                "database": "disabled",
                "mcp_servers": {
                    "database_server": "disabled",
                    "document_server": "disabled",
                    "api_server": "disabled",
                },
            }

    def test_readiness_returns_200_without_optional_crm_and_503_when_required_mcp_down(self) -> None:
        settings = Settings(
            _env_file=None,
            app_env="development",
            mcp_enabled=True,
            mcp_api_enabled=False,
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
            gemini_api_key=SecretStr("AIzaFakeReadinessCanarySecret1234567890"),
        )
        app = create_app(
            settings=settings,
            mcp_client_factory=_make_fake_mcp_client,
        )
        with TestClient(app) as client:
            _attach_scripted_agent(app, settings)
            resp_ok = client.get("/health/ready")
            assert resp_ok.status_code == 200
            payload_ok = resp_ok.json()
            assert payload_ok["status"] == "ready"
            assert payload_ok["checks"]["mcp"] == "ok"
            assert payload_ok["checks"]["database"] == "ok"
            assert payload_ok["checks"]["mcp_servers"] == {
                "database_server": "ok",
                "document_server": "ok",
                "api_server": "disabled",
            }

            # Mark required database_server actor unhealthy -> /health stays 200, /health/ready returns 503
            app.state.mcp_client_manager._actors["database_server"].process_healthy = False
            app.state.mcp_client_manager._actors["database_server"].healthy = False
            assert client.get("/health").status_code == 200
            resp_degraded = client.get("/health/ready")
            assert resp_degraded.status_code == 503
            payload_deg = resp_degraded.json()
            assert payload_deg["status"] == "not_ready"
            assert payload_deg["checks"]["mcp"] == "unavailable"
            assert payload_deg["checks"]["database"] == "unavailable"
            assert payload_deg["checks"]["mcp_servers"]["database_server"] == "unavailable"

    def test_readiness_requires_crm_when_explicitly_enabled_and_leaks_zero_secrets(self) -> None:
        secret_dsn = (
            "postgresql://intent_readonly:CanarySecretPass9876@"
            "ep-canary-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
        )
        settings = Settings(
            _env_file=None,
            app_env="production",
            mcp_enabled=True,
            mcp_api_enabled=True,
            mcp_api_base_url="https://crm-internal.example.com",
            mcp_api_allowed_hosts=["crm-internal.example.com"],
            mcp_api_auth_token=SecretStr("crm-bearer-canary-999"),
            mcp_database_url=SecretStr(secret_dsn),
            mcp_docs_root_dir=str(_BACKEND_DIR / "data" / "documents"),
            gemini_api_key=SecretStr("AIzaFakeReadinessCanarySecret1234567890"),
            readiness_diagnostic_token=SecretStr("test-readiness-canary-token"),
            agent_granted_permissions=["db:read", "api:read", "documents:read"],
        )
        app = create_app(
            settings=settings,
            mcp_client_factory=_make_fake_mcp_client,
        )
        with TestClient(app) as client:
            _attach_scripted_agent(app, settings)
            headers = {"X-Readiness-Token": "test-readiness-canary-token"}
            assert client.get("/health/ready", headers=headers).status_code == 200

            app.state.mcp_client_manager._actors["api_server"].process_healthy = False
            app.state.mcp_client_manager._actors["api_server"].healthy = False
            resp = client.get("/health/ready", headers=headers)
            assert resp.status_code == 503
            raw_text = resp.text
            for forbidden in (
                "CanarySecretPass9876",
                "ep-canary-pooler",
                "crm-internal.example.com",
                "crm-bearer-canary-999",
                "AIzaFakeReadinessCanarySecret",
                "data/documents",
                "data\\documents",
                "gemini",
                "postgresql://",
            ):
                assert forbidden not in raw_text


def _write_stateful_db_harness(tmp_path: Path, state_file: Path) -> Path:
    script = tmp_path / "stateful_db_mcp.py"
    script.write_text(
        f"""
from __future__ import annotations
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(_BACKEND_DIR)!r})
import psycopg
from psycopg_pool import PoolTimeout
from app.mcp.servers.database_server import DatabaseQueryExecutor, create_database_mcp_server

STATE_FILE = Path({str(state_file)!r})

class _StatefulPool:
    def open(self, *, wait: bool = False, timeout: float = 10.0) -> None:
        del wait, timeout

    def close(self) -> None:
        pass

    @contextmanager
    def connection(self, timeout: float | None = None):
        del timeout
        mode = STATE_FILE.read_text(encoding="utf-8").strip() if STATE_FILE.exists() else "ok"
        if mode == "warming":
            raise PoolTimeout("pool still warming")
        if mode == "slow":
            time.sleep(0.5)
            raise PoolTimeout("acquisition timeout")
        if mode == "down":
            raise psycopg.OperationalError(
                "FATAL connection failed postgresql://intent_readonly:CanaryPass777@ep-secret.neon.tech/neondb"
            )

        class _Conn:
            @contextmanager
            def transaction(self):
                yield
            def execute(self, sql: str, params=None):
                del sql, params
                return SimpleNamespace(fetchone=lambda: {{"ready": 1}}, fetchmany=lambda _n: [])

        yield _Conn()

executor = DatabaseQueryExecutor(pool=_StatefulPool(), acquire_timeout_seconds=0.2)
server = create_database_mcp_server(executor)
server.run(transport="stdio")
""",
        encoding="utf-8",
    )
    return script


class TestDatabaseReadinessProbes:
    def test_real_subprocess_distinguishes_pool_failure_recovery_and_tool_surface(
        self,
        tmp_path: Path,
    ) -> None:
        state_file = tmp_path / "pool_mode.txt"
        state_file.write_text("warming", encoding="utf-8")
        harness = _write_stateful_db_harness(tmp_path, state_file)

        docs_root = tmp_path / "docs"
        docs_root.mkdir()
        (docs_root / "leave.md").write_text("# Leave\n15 days leave.\n", encoding="utf-8")

        settings = Settings(
            _env_file=None,
            app_env="development",
            mcp_enabled=True,
            mcp_api_enabled=False,
            mcp_database_url=SecretStr(_READONLY_DSN),
            mcp_docs_root_dir=str(docs_root),
            mcp_startup_timeout_seconds=15.0,
            mcp_tool_timeout_seconds=10.0,
        )

        def _client_factory(cfg: MCPServerConfig) -> Any:
            from mcp import Client, StdioServerParameters
            from mcp.client.stdio import get_default_environment

            if cfg.name == "database_server":
                params = StdioServerParameters(
                    command=sys.executable,
                    args=[str(harness)],
                    cwd=str(_BACKEND_DIR),
                    env={**get_default_environment()},
                )
                return Client(params, read_timeout_seconds=cfg.tool_timeout_seconds)
            if cfg.name == "document_server":
                # Keep real document_server in local sandbox mode (no pgvector DB needed in test)
                env_map = {**get_default_environment(), **cfg.resolve_subprocess_env()}
                env_map["MCP_DOCS_VECTOR_ENABLED"] = "false"
                params = StdioServerParameters(
                    command=cfg.command,
                    args=list(cfg.args),
                    cwd=cfg.cwd,
                    env=env_map,
                )
                return Client(params, read_timeout_seconds=cfg.tool_timeout_seconds)
            raise AssertionError(f"Unexpected server: {cfg.name}")

        app = create_app(settings=settings, mcp_client_factory=_client_factory)
        with TestClient(app) as client:
            _attach_scripted_agent(app, settings)
            mgr: MCPClientManager = app.state.mcp_client_manager
            # Keep unit test transitions instant without waiting 2s TTL cache
            mgr._readiness_cache_ttl_seconds = 0.0
            mgr._readiness_failure_cache_ttl_seconds = 0.0

            # 1. Public MCP surface remains strictly the 4 DB tools (no readiness tool leaked).
            discovered = {t.name for t in mgr.list_discovered_tools()["database_server"]}
            assert discovered == {
                "db_get_employee_details",
                "db_get_projects",
                "db_get_tasks",
                "db_get_department_info",
            }

            # 2. MCP process started cleanly, but its own DB pool cannot connect yet -> 503 + healthy=False
            r1 = client.get("/health/ready")
            assert r1.status_code == 503
            b1 = r1.json()
            assert b1["status"] == "not_ready"
            assert b1["checks"]["mcp"] == "ok"
            assert b1["checks"]["database"] == "not_ready"
            assert b1["checks"]["mcp_servers"] == {
                "database_server": "unavailable",
                "document_server": "ok",
                "api_server": "disabled",
            }
            assert mgr.get_process_health()["database_server"] is True
            assert mgr.get_server_health()["database_server"] is False

            # 3. DB pool becomes usable -> actor healthy flips True & /health/ready returns 200
            state_file.write_text("ok", encoding="utf-8")
            r2 = client.get("/health/ready")
            assert r2.status_code == 200
            b2 = r2.json()
            assert b2["status"] == "ready"
            assert b2["checks"]["mcp"] == "ok"
            assert b2["checks"]["database"] == "ok"
            assert b2["checks"]["mcp_servers"] == {
                "database_server": "ok",
                "document_server": "ok",
                "api_server": "disabled",
            }
            assert mgr.get_server_health()["database_server"] is True

            # 4. DB becomes unavailable after startup -> actor healthy flips False, /health/ready 503, zero secret leak
            state_file.write_text("down", encoding="utf-8")
            r3 = client.get("/health/ready")
            assert r3.status_code == 503
            b3 = r3.json()
            assert b3["status"] == "not_ready"
            assert b3["checks"]["mcp"] == "ok"
            assert b3["checks"]["database"] == "unavailable"
            assert b3["checks"]["mcp_servers"]["database_server"] == "unavailable"
            assert mgr.get_server_health()["database_server"] is False
            for forbidden in ("CanaryPass777", "ep-secret.neon.tech", "OperationalError", "postgresql://"):
                assert forbidden not in r3.text

            # 5. Acquisition timeout in subprocess pool is bounded & marks actor unready
            state_file.write_text("slow", encoding="utf-8")
            t0 = time.perf_counter()
            r4 = client.get("/health/ready")
            elapsed = time.perf_counter() - t0
            assert r4.status_code == 503
            assert elapsed < 2.0
            assert r4.json()["checks"]["database"] == "unavailable"
            assert mgr.get_server_health()["database_server"] is False

    def test_manager_coalesces_concurrent_readiness_probes_via_actor(self) -> None:
        probe_calls = {"count": 0}

        def _counting_client(cfg: MCPServerConfig) -> Any:
            class _Session:
                async def __aenter__(self) -> _Session:
                    return self

                async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                    return None

                async def list_tools(self, cursor: str | None = None) -> SimpleNamespace:
                    del cursor
                    return SimpleNamespace(tools=[], next_cursor=None)

                async def read_resource(self, uri: str) -> SimpleNamespace:
                    assert uri == "internal://readiness/pool"
                    await asyncio.sleep(0.05)
                    probe_calls["count"] += 1
                    return SimpleNamespace(contents=[SimpleNamespace(text='{"status": "ok"}')])

            return _Session()

        async def _run() -> None:
            mgr = MCPClientManager(
                servers=[
                    MCPServerConfig(name="database_server", command="fake"),
                    MCPServerConfig(name="document_server", command="fake"),
                ],
                allowlist=build_default_mcp_allowlist(),
                client_factory=_counting_client,
                readiness_cache_ttl_seconds=2.0,
            )
            await mgr.startup()
            try:
                results = await asyncio.gather(
                    *(mgr.check_database_readiness() for _ in range(10))
                )
                assert results == ["ok"] * 10
                # Coalesced singleflight lock: 1 probe per DB-backed server (2 total), NOT 20!
                assert probe_calls["count"] == 2
            finally:
                await mgr.shutdown()

        asyncio.run(_run())

    def test_document_vector_repository_check_ready_handles_states(self, tmp_path: Path) -> None:
        docs_root = tmp_path / "docs"
        docs_root.mkdir()
        (docs_root / "a.md").write_text("# A\nhello\n", encoding="utf-8")

        # 1. Local-only DocumentRepositoryExecutor returns ok without DB
        local_exec = create_document_mcp_server.__globals__["DocumentRepositoryExecutor"](
            root_dir=docs_root,
        )
        assert local_exec.check_ready() == "ok"

        # 2. Vector repo transitions: unopened -> not_ready, open+ok -> ok, broken -> unavailable
        class _DummyVecPool:
            def __init__(self) -> None:
                self.mode = "ok"

            def open(self, *, wait: bool = False, timeout: float = 10.0) -> None:
                del wait, timeout

            def close(self) -> None:
                pass

            @contextmanager
            def connection(self, timeout: float | None = None) -> Any:
                del timeout
                if self.mode == "timeout":
                    raise PoolTimeout("timeout")
                if self.mode == "down":
                    raise psycopg.OperationalError("down")

                class _Conn:
                    @contextmanager
                    def transaction(self) -> Any:
                        yield

                    def execute(self, sql: str, params: Any = None) -> Any:
                        del sql, params
                        return SimpleNamespace(fetchone=lambda: {"ready": 1})

                yield _Conn()

        vec_pool = _DummyVecPool()
        vec_repo = ReadOnlyDocumentVectorRepository(pool=vec_pool)
        # Note: pool injected sets _opened=True; verify explicit open/close & fault states
        assert vec_repo.check_ready() == "ok"
        vec_pool.mode = "down"
        assert vec_repo.check_ready() == "unavailable"
        vec_repo.close()
        assert vec_repo.check_ready() == "not_ready"

    def test_conftest_preserves_explicit_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert Settings().gemini_api_key is None
        assert Settings().mcp_database_url is None
        monkeypatch.setenv("GEMINI_API_KEY", "AIzaExplicitOverrideUnitTest123456")
        assert Settings().gemini_api_key is not None
        assert Settings().gemini_api_key.get_secret_value() == "AIzaExplicitOverrideUnitTest123456"
