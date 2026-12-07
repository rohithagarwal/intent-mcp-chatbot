from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.mcp import (
    MCPClientManager,
    MCPServerConfig,
    MCPToolNotAllowedError,
    build_default_mcp_allowlist,
)
from app.mcp.servers.database_server import (
    DatabaseQueryExecutor,
    is_neon_pooled_dsn,
    validate_database_dsn,
)
from app.skills.schemas import (
    DepartmentRecord,
    EmployeeRecord,
    ExecutionContext,
    ProjectRecord,
    TaskRecord,
)

# Import provisioning module from backend/scripts/
_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from scripts.provision_neon_db import (  # noqa: E402
    build_pooled_runtime_template,
    provision_database,
    validate_provisioning_inputs,
)


class _RecordingCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        return self._rows[:size]


class _RecordingTransaction:
    def __init__(self, events: list[str], *, fail_on_exit: bool = False) -> None:
        self._events = events
        self._fail_on_exit = fail_on_exit

    def __enter__(self) -> _RecordingTransaction:
        self._events.append("tx_begin")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc_type is not None or self._fail_on_exit:
            self._events.append("tx_rollback")
        else:
            self._events.append("tx_commit")
        return False


class _RecordingConnection:
    def __init__(
        self,
        events: list[str],
        executed: list[tuple[str, Any]],
        *,
        rows: list[dict[str, Any]] | None = None,
        fail_sql: str | None = None,
    ) -> None:
        self._events = events
        self._executed = executed
        self._rows = rows or []
        self._fail_sql = fail_sql

    def transaction(self) -> _RecordingTransaction:
        return _RecordingTransaction(self._events)

    def execute(self, sql: str, params: Any = None) -> _RecordingCursor:
        self._events.append(f"exec:{sql.split()[0].upper()}")
        self._executed.append((sql, list(params) if params is not None else None))
        if self._fail_sql and self._fail_sql in sql:
            raise RuntimeError(
                "Simulated query error for postgresql://ro_user:TopSecretPass99@ep-123-pooler.us-east-2.aws.neon.tech/neondb"
            )
        return _RecordingCursor(self._rows)


class _RecordingPool:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        fail_sql: str | None = None,
    ) -> None:
        self.events: list[str] = []
        self.executed: list[tuple[str, Any]] = []
        self._rows = rows or []
        self._fail_sql = fail_sql
        self.opened = False
        self.closed = False

    def open(self, wait: bool = True, timeout: float = 10.0) -> None:
        del wait, timeout
        self.opened = True

    def close(self) -> None:
        self.closed = True

    @contextmanager
    def connection(self) -> Any:
        self.events.append("pool_acquire")
        conn = _RecordingConnection(
            self.events,
            self.executed,
            rows=self._rows,
            fail_sql=self._fail_sql,
        )
        try:
            yield conn
        finally:
            self.events.append("pool_release")


class TestNeonDSNAndSettingsValidation:
    def test_validates_neon_pooled_dsn_and_enforces_tls(self) -> None:
        pooled_dsn = (
            "postgresql://intent_readonly:StrongPass123456@"
            "ep-dawn-1234-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
        )
        direct_dsn = (
            "postgresql://neondb_admin:AdminPass123456@"
            "ep-dawn-1234.us-east-2.aws.neon.tech/neondb?sslmode=require"
        )
        assert validate_database_dsn(pooled_dsn) == pooled_dsn
        assert is_neon_pooled_dsn(pooled_dsn) is True
        assert is_neon_pooled_dsn(direct_dsn) is False

        # Local dev DSN without sslmode allowed for localhost only
        assert validate_database_dsn("postgresql://ro:pass123456789012@localhost:5432/appdb").startswith(
            "postgresql://"
        )

        with pytest.raises(ValueError, match="sslmode"):
            validate_database_dsn("postgresql://ro:pass123@ep-dawn-1234-pooler.us-east-2.aws.neon.tech/neondb")

        with pytest.raises(ValueError, match="scheme"):
            validate_database_dsn("mysql://ro:pass@localhost/neondb")

        with pytest.raises(ValueError, match="credentials"):
            validate_database_dsn("postgresql://ep-dawn-1234-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require")

    def test_settings_separates_and_protects_runtime_and_admin_urls(self) -> None:
        settings = Settings(
            mcp_database_url="  ",
            neon_admin_database_url="postgresql://admin:AdminSecret123456@localhost/db",
        )
        assert settings.mcp_database_url is None
        assert settings.neon_admin_database_url is not None
        assert "AdminSecret123456" not in repr(settings)
        assert settings.mcp_db_statement_timeout_ms == 5000
        assert settings.mcp_db_max_rows == 50


class TestDatabaseTransactionSafety:
    def test_executes_pooled_readonly_transaction_with_local_timeout(self) -> None:
        sample_row = {
            "employee_id": "EMP-101",
            "name": "Rohit Sharma",
            "role": "Senior AI Engineer",
            "department": "AI Engineering",
            "email": "rohit.sharma@synthetic-demo.local",
            "is_synthetic": True,
        }
        pool = _RecordingPool(rows=[sample_row])
        executor = DatabaseQueryExecutor(pool=pool, statement_timeout_ms=4500, max_rows=25)

        result = executor.get_employee_details(employee_name="Rohit")
        assert result["count"] == 1
        assert result["employees"] == [sample_row]
        assert result["source"] == "neon_postgres:employees"

        # Exact transaction safety lifecycle: SET TRANSACTION READ ONLY + local set_config before SELECT
        assert pool.events == [
            "pool_acquire",
            "tx_begin",
            "exec:SET",
            "exec:SELECT",
            "exec:SELECT",
            "tx_commit",
            "pool_release",
        ]
        assert pool.executed[0] == ("SET TRANSACTION READ ONLY", None)
        assert pool.executed[1] == (
            "SELECT set_config('statement_timeout', %s, true)",
            ["4500"],
        )
        # Ensure session-level setting is never used
        assert all("default_transaction_read_only" not in sql for sql, _ in pool.executed)
        sql, params = pool.executed[2]
        assert sql.startswith("SELECT employee_id, name, role, department, email, is_synthetic FROM employees")
        assert "ESCAPE '\\'" in sql
        assert params == ["%Rohit%", 25]

    def test_rollback_releases_pool_connection_and_sanitizes_credentials(self) -> None:
        pool = _RecordingPool(fail_sql="FROM projects")
        executor = DatabaseQueryExecutor(pool=pool)

        with pytest.raises(RuntimeError) as exc_info:
            executor.get_projects(project_status="pending")

        assert pool.events == [
            "pool_acquire",
            "tx_begin",
            "exec:SET",
            "exec:SELECT",
            "exec:SELECT",
            "tx_rollback",
            "pool_release",
        ]
        assert "TopSecretPass99" not in str(exc_info.value)
        assert "***REDACTED***" in str(exc_info.value)

    def test_escapes_like_wildcards_blocks_sql_injection_and_rejects_non_select(self) -> None:
        pool = _RecordingPool(rows=[])
        executor = DatabaseQueryExecutor(pool=pool, max_rows=10)

        payload = "Rohit'; DROP TABLE employees; --_%\\"
        executor.get_employee_details(employee_name=payload)
        sql, params = pool.executed[2]
        assert "DROP TABLE" not in sql
        assert params == ["%Rohit'; DROP TABLE employees; --\\_\\%\\\\%", 10]

        executor.get_projects(project_status="all", department_name="AI")
        proj_sql, proj_params = pool.executed[5]
        assert "LOWER(status)" not in proj_sql
        assert proj_params == ["%AI%", 10]

        executor.get_tasks(employee_id="EMP-101", task_status="pending")
        task_sql, task_params = pool.executed[8]
        assert "INNER JOIN employees e" in task_sql
        assert task_params == ["EMP-101", "pending", 10]

        with pytest.raises(ValueError, match="Only parameterized SELECT"):
            executor._run_readonly_select("DELETE FROM employees", [])

        with pytest.raises(ValueError, match="exceeds maximum length"):
            executor.get_department_info(department_name="x" * 201)


class TestProvisioningSeparationAndSeedSQL:
    def test_rejects_missing_or_shared_admin_credentials(self) -> None:
        with pytest.raises(ValueError, match="NEON_ADMIN_DATABASE_URL"):
            validate_provisioning_inputs(
                admin_dsn=None,
                readonly_role="intent_readonly",
                readonly_password="StrongPassword123456",
            )

        with pytest.raises(ValueError, match="must differ"):
            validate_provisioning_inputs(
                admin_dsn="postgresql://intent_readonly:AdminPass123456@localhost/neondb",
                readonly_role="intent_readonly",
                readonly_password="StrongPassword123456",
            )

        template = build_pooled_runtime_template(
            "postgresql://neondb_owner:Secret1234567890@ep-mute-1.us-east-2.aws.neon.tech/neondb?sslmode=require",
            "intent_readonly",
        )
        assert "***PASSWORD***" in template
        assert "Secret1234567890" not in template
        assert "ep-mute-1-pooler.us-east-2.aws.neon.tech" in template

    def test_provision_database_grants_select_only_on_approved_tables(self) -> None:
        recorded_sql: list[str] = []

        class _FakeAdminCursor:
            def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
                self._rows = rows or []

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

            def fetchall(self) -> list[tuple[Any, ...]]:
                return list(self._rows)

        class _FakeAdminTx:
            def __enter__(self) -> _FakeAdminTx:
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        class _FakeAdminConn:
            def __init__(self, *, existing_role: bool = False, memberships: list[tuple[str]] | None = None) -> None:
                self._existing_role = existing_role
                self._memberships = memberships or []

            def __enter__(self) -> _FakeAdminConn:
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

            def transaction(self) -> _FakeAdminTx:
                return _FakeAdminTx()

            def execute(self, statement: Any, params: Any = None) -> _FakeAdminCursor:
                del params
                stmt = str(statement)
                recorded_sql.append(stmt)
                if "SELECT 1 FROM pg_roles" in stmt:
                    return _FakeAdminCursor([(1,)] if self._existing_role else [])
                if "FROM pg_auth_members" in stmt:
                    return _FakeAdminCursor(self._memberships)
                return _FakeAdminCursor([])

        # 1. CREATE ROLE path with zero memberships
        template = provision_database(
            admin_dsn="postgresql://neondb_owner:AdminSecret123456@ep-1.us-east-2.aws.neon.tech/neondb?sslmode=require",
            readonly_role="intent_readonly",
            readonly_password="ReadonlyPass12345678",
            conn_factory=lambda _dsn, connect_timeout=10: _FakeAdminConn(existing_role=False, memberships=[]),
        )
        assert "intent_readonly:***PASSWORD***@ep-1-pooler.us-east-2.aws.neon.tech" in template
        joined = "\n".join(recorded_sql)
        assert "CREATE TABLE IF NOT EXISTS employees" in joined
        assert "EMP-101" in joined
        assert "PRJ-204" in joined
        assert "TSK-303" in joined
        assert "CREATE ROLE" in joined
        assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS" in joined
        assert "FROM pg_auth_members" in joined
        assert "REVOKE ALL ON SCHEMA public FROM" in joined
        assert "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM" in joined
        assert "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM" in joined
        assert "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM" in joined

        grant_lines = [stmt for stmt in recorded_sql if "GRANT SELECT ON TABLE" in stmt]
        assert len(grant_lines) == 4
        for tbl in ("departments", "employees", "projects", "tasks"):
            assert any(tbl in stmt for stmt in grant_lines)
        assert not any(
            verb in stmt
            for stmt in recorded_sql
            if "GRANT " in stmt
            for verb in ("INSERT", "UPDATE", "DELETE", "CREATE", "ALL PRIVILEGES", "ALTER DEFAULT")
        )

        # 2. ALTER ROLE path also enforces NOBYPASSRLS
        recorded_sql.clear()
        provision_database(
            admin_dsn="postgresql://neondb_owner:AdminSecret123456@ep-1.us-east-2.aws.neon.tech/neondb?sslmode=require",
            readonly_role="intent_readonly",
            readonly_password="ReadonlyPass12345678",
            conn_factory=lambda _dsn, connect_timeout=10: _FakeAdminConn(existing_role=True, memberships=[]),
        )
        alter_joined = "\n".join(recorded_sql)
        assert "ALTER ROLE" in alter_joined
        assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS" in alter_joined

        # 3. Unexpected pg_auth_members membership fails provisioning clearly
        recorded_sql.clear()
        with pytest.raises(ValueError, match="pg_read_all_data"):
            provision_database(
                admin_dsn="postgresql://neondb_owner:AdminSecret123456@ep-1.us-east-2.aws.neon.tech/neondb?sslmode=require",
                readonly_role="intent_readonly",
                readonly_password="ReadonlyPass12345678",
                conn_factory=lambda _dsn, connect_timeout=10: _FakeAdminConn(
                    existing_role=True,
                    memberships=[("pg_read_all_data",)],
                ),
            )
        assert not any("GRANT SELECT ON TABLE" in stmt for stmt in recorded_sql)


class TestDatabaseMCPServerStdioE2E:
    def test_database_server_stdio_roundtrip_and_permission_enforcement(self, tmp_path: Path) -> None:
        harness = tmp_path / "run_db_mcp_harness.py"
        harness.write_text(
            """
import sys
from contextlib import contextmanager
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[0] if False else Path(r"%s")
sys.path.insert(0, str(BACKEND_DIR))

from app.mcp.servers.database_server import DatabaseQueryExecutor, create_database_mcp_server

class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
    def fetchmany(self, size):
        return self._rows[:size]

class _FakeTx:
    def __enter__(self): return self
    def __exit__(self, *args): return False

class _FakeConn:
    def transaction(self): return _FakeTx()
    def execute(self, sql, params=None):
        if sql.startswith("SET "):
            return _FakeCursor([])
        if "FROM employees" in sql and "INNER JOIN" not in sql:
            return _FakeCursor([{
                "employee_id": "EMP-101",
                "name": "Rohit Sharma",
                "role": "Senior AI Engineer",
                "department": "AI Engineering",
                "email": "rohit.sharma@synthetic-demo.local",
                "is_synthetic": True,
            }])
        if "FROM projects" in sql:
            return _FakeCursor([{
                "project_id": "PRJ-201",
                "project_name": "MCP Gateway Rollout",
                "owner_employee": "Rohit Sharma",
                "owner_employee_id": "EMP-101",
                "status": "pending",
                "department": "AI Engineering",
                "deadline": "2027-01-15",
                "is_synthetic": True,
            }])
        if "FROM tasks" in sql:
            return _FakeCursor([{
                "task_id": "TSK-301",
                "title": "Define MCP tool allowlist schema",
                "project_name": "MCP Gateway Rollout",
                "assignee": "Rohit Sharma",
                "status": "pending",
                "is_synthetic": True,
            }])
        if "FROM departments" in sql:
            return _FakeCursor([{
                "department_name": "AI Engineering",
                "head": "Rohit Sharma",
                "employee_count": 12,
                "active_projects_count": 2,
                "is_synthetic": True,
            }])
        return _FakeCursor([])

class _FakePool:
    @contextmanager
    def connection(self):
        yield _FakeConn()

executor = DatabaseQueryExecutor(pool=_FakePool())
create_database_mcp_server(executor).run(transport="stdio")
"""
            % str(_BACKEND_DIR),
            encoding="utf-8",
        )

        async def _run() -> None:
            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="database_server",
                        command=sys.executable,
                        args=(str(harness),),
                    )
                ],
                allowlist=build_default_mcp_allowlist(),
            )
            await manager.startup()
            try:
                discovered = {d.name for d in manager.list_discovered_tools()["database_server"]}
                assert discovered == {
                    "db_get_employee_details",
                    "db_get_projects",
                    "db_get_tasks",
                    "db_get_department_info",
                }

                # Deny-by-default blocks caller without db:read
                with pytest.raises(MCPToolNotAllowedError):
                    await manager.call_tool(
                        "database_server",
                        "db_get_projects",
                        {},
                        ExecutionContext(request_id="no-perm", granted_permissions=frozenset(["api:read"])),
                    )

                ctx = ExecutionContext(request_id="db-e2e", granted_permissions=frozenset(["db:read"]))

                emp_res = await manager.call_tool(
                    "database_server",
                    "db_get_employee_details",
                    {"employee_name": "Rohit"},
                    ctx,
                )
                assert [EmployeeRecord.model_validate(r).employee_id for r in emp_res.data["employees"]] == ["EMP-101"]

                prj_res = await manager.call_tool(
                    "database_server",
                    "db_get_projects",
                    {"project_status": "pending"},
                    ctx,
                )
                assert [ProjectRecord.model_validate(r).project_id for r in prj_res.data["projects"]] == ["PRJ-201"]

                tsk_res = await manager.call_tool(
                    "database_server",
                    "db_get_tasks",
                    {"task_status": "pending"},
                    ctx,
                )
                assert [TaskRecord.model_validate(r).task_id for r in tsk_res.data["tasks"]] == ["TSK-301"]

                dept_res = await manager.call_tool(
                    "database_server",
                    "db_get_department_info",
                    {"department_name": "AI Engineering"},
                    ctx,
                )
                assert [DepartmentRecord.model_validate(r).department_name for r in dept_res.data["departments"]] == [
                    "AI Engineering"
                ]
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    def test_entrypoint_rejects_missing_insecure_or_admin_env_without_secret_leak(self) -> None:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "MCP_DATABASE_URL": "postgresql://ro:LeakedSecret999@ep-1.aws.neon.tech/neondb",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "app.mcp.servers.database_server"],
            cwd=str(_BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode != 0
        assert "sslmode" in proc.stderr.lower()
        assert "LeakedSecret999" not in proc.stderr

        # Admin credential must also be rejected if ever supplied to database_server subprocess
        admin_leak_env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "MCP_DATABASE_URL": "postgresql://ro:SafePass123456@localhost/neondb",
            "NEON_ADMIN_DATABASE_URL": "postgresql://admin:AdminLeak999@localhost/neondb",
        }
        admin_proc = subprocess.run(
            [sys.executable, "-m", "app.mcp.servers.database_server"],
            cwd=str(_BACKEND_DIR),
            env=admin_leak_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert admin_proc.returncode != 0
        assert "NEON_ADMIN_DATABASE_URL" in admin_proc.stderr
        assert "AdminLeak999" not in admin_proc.stderr
        assert "SafePass123456" not in admin_proc.stderr
