"""Read-only Neon PostgreSQL MCP server exposing approved business record tools.

Runtime strategy for Neon PgBouncer transaction pooling (`-pooler`):
- Connects using the restricted `SELECT`-only PostgreSQL role supplied via `MCP_DATABASE_URL`.
- Disables server-side prepared statements (`prepare_threshold=None`) for transaction-pooling safety.
- Executes every tool call inside an explicit transaction applying:
  1. `SET TRANSACTION READ ONLY` (transaction-scoped, not session-scoped)
  2. `SELECT set_config('statement_timeout', %s, true)` (transaction-local timeout in ms)
  3. Fixed parameterized `SELECT` queries only, bounded by `LIMIT`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

from mcp import types
from mcp.server.lowlevel.server import HandlerEntry
from mcp.server.mcpserver import MCPServer
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

_LOCAL_DB_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ALLOWED_SSL_MODES = frozenset({"require", "verify-ca", "verify-full"})
_MAX_FILTER_LENGTH = 200
_SENSITIVE_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/]+:)[^@\s/]+(@)")


def _sanitize_db_error(message: str, dsn: str | None = None) -> str:
    """Scrub passwords and full connection strings from database error text."""
    sanitized = _SENSITIVE_URL_RE.sub(r"\1***REDACTED***\2", message)
    if dsn:
        parsed = urlparse(dsn)
        if parsed.password and parsed.password in sanitized:
            sanitized = sanitized.replace(parsed.password, "***REDACTED***")
        if dsn in sanitized:
            sanitized = sanitized.replace(dsn, "***REDACTED_DSN***")
    return sanitized[:300]


def validate_database_dsn(dsn: str) -> str:
    """Validate runtime PostgreSQL DSN structure and enforce TLS on remote hosts."""
    cleaned = dsn.strip()
    if not cleaned:
        raise ValueError("MCP_DATABASE_URL must be configured and non-empty.")

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"postgresql", "postgres"}:
        raise ValueError("MCP_DATABASE_URL must use 'postgresql://' or 'postgres://' scheme.")
    if not parsed.hostname:
        raise ValueError("MCP_DATABASE_URL must include a database hostname.")
    if not parsed.username or not parsed.password:
        raise ValueError("MCP_DATABASE_URL must include explicit username and password credentials.")
    if not parsed.path or parsed.path == "/":
        raise ValueError("MCP_DATABASE_URL must include a database name.")

    hostname = parsed.hostname.lower()
    if hostname not in _LOCAL_DB_HOSTS:
        query = parse_qs(parsed.query)
        ssl_modes = [mode.strip().lower() for mode in query.get("sslmode", ())]
        if not any(mode in _ALLOWED_SSL_MODES for mode in ssl_modes):
            raise ValueError(
                "Remote PostgreSQL MCP_DATABASE_URL must require TLS (sslmode=require|verify-ca|verify-full)."
            )
    return cleaned


def is_neon_pooled_dsn(dsn: str) -> bool:
    """Return True when the DSN host uses a Neon PgBouncer `-pooler` endpoint."""
    parsed = urlparse(dsn.strip())
    hostname = (parsed.hostname or "").lower()
    return "-pooler." in hostname


def _normalize_filter(value: str | None, field_name: str) -> str | None:
    """Normalize optional string filters and enforce strict length bounds."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Filter '{field_name}' must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_FILTER_LENGTH:
        raise ValueError(
            f"Filter '{field_name}' exceeds maximum length of {_MAX_FILTER_LENGTH} characters."
        )
    return cleaned


def _escape_like(term: str) -> str:
    """Escape SQL LIKE/ILIKE wildcards so user filters act as literal substrings."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class DatabaseQueryExecutor:
    """Executes fixed parameterized read-only SELECT queries over a pooled Postgres connection."""

    def __init__(
        self,
        *,
        pool: Any | None = None,
        dsn: str | None = None,
        statement_timeout_ms: int = 5000,
        max_rows: int = 50,
        min_size: int = 1,
        max_size: int = 5,
        acquire_timeout_seconds: float = 10.0,
    ) -> None:
        if not 500 <= int(statement_timeout_ms) <= 30000:
            raise ValueError("statement_timeout_ms must be between 500 and 30000.")
        if not 1 <= int(max_rows) <= 200:
            raise ValueError("max_rows must be between 1 and 200.")
        if not 0.05 <= float(acquire_timeout_seconds) <= 60.0:
            raise ValueError("acquire_timeout_seconds must be between 0.05 and 60.0.")

        self._statement_timeout_ms = int(statement_timeout_ms)
        self._max_rows = int(max_rows)
        self._acquire_timeout_seconds = float(acquire_timeout_seconds)
        self._raw_dsn: str | None = None
        self._opened: bool = pool is not None
        self._has_connected_once: bool = False
        self._probe_lock = threading.Lock()

        if pool is not None:
            self._pool = pool
        else:
            if dsn is None:
                raise ValueError("Either pool or dsn must be supplied.")
            validated_dsn = validate_database_dsn(dsn)
            self._raw_dsn = validated_dsn
            pool_kwargs: dict[str, Any] = {
                "conninfo": validated_dsn,
                "min_size": min_size,
                "max_size": max_size,
                "open": False,
                "timeout": self._acquire_timeout_seconds,
                "max_idle": 300.0,
                "max_lifetime": 1800.0,
                "reconnect_timeout": 15.0,
                "kwargs": {
                    "prepare_threshold": None,
                    "row_factory": dict_row,
                    "connect_timeout": 5,
                },
            }
            if hasattr(ConnectionPool, "check_connection"):
                pool_kwargs["check"] = ConnectionPool.check_connection
            self._pool = ConnectionPool(**pool_kwargs)

    def _acquire_connection(self) -> Any:
        """Acquire a pooled connection using bounded timeout when supported by the pool."""
        if isinstance(self._pool, ConnectionPool):
            return self._pool.connection(timeout=self._acquire_timeout_seconds)
        try:
            sig = inspect.signature(self._pool.connection)
            if "timeout" in sig.parameters:
                return self._pool.connection(timeout=self._acquire_timeout_seconds)
        except (TypeError, ValueError):
            pass
        return self._pool.connection()

    def open(self, *, wait: bool = False, timeout: float = 10.0) -> None:
        """Open underlying connection pool without blocking MCP startup by default."""
        open_fn = getattr(self._pool, "open", None)
        if callable(open_fn):
            if wait:
                open_fn(wait=True, timeout=timeout)
            else:
                open_fn(wait=False)
        self._opened = True

    def close(self) -> None:
        """Close underlying connection pool if supported."""
        self._opened = False
        close_fn = getattr(self._pool, "close", None)
        if callable(close_fn):
            close_fn()

    def check_ready(self) -> Literal["ok", "not_ready", "unavailable"]:
        """Run a coalesced, bounded, read-only SQL probe over the executor's own pool."""
        if not self._opened:
            return "not_ready"
        with self._probe_lock:
            try:
                with self._acquire_connection() as conn:
                    with conn.transaction():
                        conn.execute("SET TRANSACTION READ ONLY")
                        conn.execute(
                            "SELECT set_config('statement_timeout', %s, true)",
                            (str(self._statement_timeout_ms),),
                        )
                        cursor = conn.execute("SELECT 1 AS ready")
                        row = cursor.fetchone()
                if row is None:
                    return "unavailable"
                ok = row.get("ready") == 1 if isinstance(row, dict) else (bool(row) and row[0] == 1)
                if ok:
                    self._has_connected_once = True
                    return "ok"
                return "unavailable"
            except (PoolTimeout, TimeoutError):
                return "not_ready" if not self._has_connected_once else "unavailable"
            except Exception:  # noqa: BLE001
                return "unavailable"

    def _run_readonly_select(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        """Acquire a pooled connection, enforce read-only tx + local timeout, and run SELECT."""
        if not sql.lstrip().upper().startswith("SELECT "):
            raise ValueError("Only parameterized SELECT queries are permitted.")

        try:
            with self._acquire_connection() as conn:
                with conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(self._statement_timeout_ms),),
                    )
                    cursor = conn.execute(sql, params)
                    rows = cursor.fetchmany(self._max_rows)
            return [dict(row) for row in rows]
        except Exception as exc:
            safe_msg = _sanitize_db_error(str(exc), self._raw_dsn)
            raise RuntimeError(f"PostgreSQL read query failed: {type(exc).__name__}: {safe_msg}") from exc

    def get_employee_details(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve approved employee records matching optional filters."""
        emp_id = _normalize_filter(employee_id, "employee_id")
        emp_name = _normalize_filter(employee_name, "employee_name")

        clauses: list[str] = ["is_synthetic = TRUE"]
        params: list[Any] = []
        if emp_id:
            clauses.append("LOWER(employee_id) = LOWER(%s)")
            params.append(emp_id)
        if emp_name:
            clauses.append(r"name ILIKE %s ESCAPE '\'")
            params.append(_escape_like(emp_name))

        sql = (
            "SELECT employee_id, name, role, department, email, is_synthetic "
            f"FROM employees WHERE {' AND '.join(clauses)} "
            "ORDER BY employee_id ASC LIMIT %s"
        )
        params.append(self._max_rows)
        employees = self._run_readonly_select(sql, params)
        return {
            "employees": employees,
            "count": len(employees),
            "source": "neon_postgres:employees",
        }

    def get_projects(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
        project_name: str | None = None,
        project_status: str | None = None,
        department_name: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve approved project assignment records matching optional filters."""
        emp_id = _normalize_filter(employee_id, "employee_id")
        emp_name = _normalize_filter(employee_name, "employee_name")
        proj_name = _normalize_filter(project_name, "project_name")
        proj_status = _normalize_filter(project_status, "project_status")
        dept_name = _normalize_filter(department_name, "department_name")

        clauses: list[str] = ["is_synthetic = TRUE"]
        params: list[Any] = []
        if emp_id:
            clauses.append("LOWER(owner_employee_id) = LOWER(%s)")
            params.append(emp_id)
        if emp_name:
            clauses.append(r"owner_employee ILIKE %s ESCAPE '\'")
            params.append(_escape_like(emp_name))
        if proj_name:
            clauses.append(r"project_name ILIKE %s ESCAPE '\'")
            params.append(_escape_like(proj_name))
        if dept_name:
            clauses.append(r"department ILIKE %s ESCAPE '\'")
            params.append(_escape_like(dept_name))
        if proj_status and proj_status.lower() != "all":
            clauses.append("LOWER(status) = LOWER(%s)")
            params.append(proj_status)

        sql = (
            "SELECT project_id, project_name, owner_employee, owner_employee_id, "
            "status, department, deadline, is_synthetic "
            f"FROM projects WHERE {' AND '.join(clauses)} "
            "ORDER BY project_id ASC LIMIT %s"
        )
        params.append(self._max_rows)
        projects = self._run_readonly_select(sql, params)
        return {
            "projects": projects,
            "count": len(projects),
            "source": "neon_postgres:projects",
        }

    def get_tasks(
        self,
        *,
        project_name: str | None = None,
        employee_name: str | None = None,
        employee_id: str | None = None,
        task_status: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve approved task records matching optional filters."""
        proj_name = _normalize_filter(project_name, "project_name")
        emp_name = _normalize_filter(employee_name, "employee_name")
        emp_id = _normalize_filter(employee_id, "employee_id")
        t_status = _normalize_filter(task_status, "task_status")

        joins = ""
        clauses: list[str] = ["t.is_synthetic = TRUE"]
        params: list[Any] = []

        if emp_id and not emp_name:
            joins = " INNER JOIN employees e ON LOWER(t.assignee) = LOWER(e.name)"
            clauses.append("LOWER(e.employee_id) = LOWER(%s)")
            params.append(emp_id)
        elif emp_name:
            clauses.append(r"t.assignee ILIKE %s ESCAPE '\'")
            params.append(_escape_like(emp_name))

        if proj_name:
            clauses.append(r"t.project_name ILIKE %s ESCAPE '\'")
            params.append(_escape_like(proj_name))
        if t_status and t_status.lower() != "all":
            clauses.append("LOWER(t.status) = LOWER(%s)")
            params.append(t_status)

        sql = (
            "SELECT t.task_id, t.title, t.project_name, t.assignee, t.status, t.is_synthetic "
            f"FROM tasks t{joins} WHERE {' AND '.join(clauses)} "
            "ORDER BY t.task_id ASC LIMIT %s"
        )
        params.append(self._max_rows)
        tasks = self._run_readonly_select(sql, params)
        return {
            "tasks": tasks,
            "count": len(tasks),
            "source": "neon_postgres:tasks",
        }

    def get_department_info(
        self,
        *,
        department_name: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve approved department summary records matching optional filters."""
        dept_name = _normalize_filter(department_name, "department_name")

        clauses: list[str] = ["is_synthetic = TRUE"]
        params: list[Any] = []
        if dept_name:
            clauses.append(r"department_name ILIKE %s ESCAPE '\'")
            params.append(_escape_like(dept_name))

        sql = (
            "SELECT department_name, head, employee_count, active_projects_count, is_synthetic "
            f"FROM departments WHERE {' AND '.join(clauses)} "
            "ORDER BY department_name ASC LIMIT %s"
        )
        params.append(self._max_rows)
        departments = self._run_readonly_select(sql, params)
        return {
            "departments": departments,
            "count": len(departments),
            "source": "neon_postgres:departments",
        }


def create_database_mcp_server(executor: DatabaseQueryExecutor) -> MCPServer:
    """Create and configure the read-only `database_server` MCPServer instance."""

    @asynccontextmanager
    async def _lifespan(_server: MCPServer) -> AsyncIterator[None]:
        await asyncio.to_thread(executor.open)
        try:
            yield
        finally:
            await asyncio.to_thread(executor.close)

    mcp = MCPServer("database_server", lifespan=_lifespan, log_level="WARNING")

    orig_read_resource = mcp._lowlevel_server._request_handlers.get("resources/read")

    async def _internal_read_resource(ctx: Any, params: types.ReadResourceRequestParams) -> Any:
        if str(params.uri) == "internal://readiness/pool":
            state = await asyncio.to_thread(executor.check_ready)
            return types.ReadResourceResult(
                contents=[
                    types.TextResourceContents(
                        uri=str(params.uri),
                        mimeType="application/json",
                        text=json.dumps({"status": state}),
                    )
                ]
            )
        if orig_read_resource is not None:
            return await orig_read_resource.handler(ctx, params)
        return types.ReadResourceResult(contents=[])

    mcp._lowlevel_server._request_handlers["resources/read"] = HandlerEntry(
        types.ReadResourceRequestParams,
        _internal_read_resource,
    )

    @mcp.tool()
    async def db_get_employee_details(
        employee_name: str | None = None,
        employee_id: str | None = None,
    ) -> dict[str, Any]:
        """Query read-only employee records by optional employee name or ID."""
        return await asyncio.to_thread(
            executor.get_employee_details,
            employee_name=employee_name,
            employee_id=employee_id,
        )

    @mcp.tool()
    async def db_get_projects(
        employee_name: str | None = None,
        employee_id: str | None = None,
        project_name: str | None = None,
        project_status: str | None = None,
        department_name: str | None = None,
    ) -> dict[str, Any]:
        """Query read-only project assignment records matching optional filters."""
        return await asyncio.to_thread(
            executor.get_projects,
            employee_name=employee_name,
            employee_id=employee_id,
            project_name=project_name,
            project_status=project_status,
            department_name=department_name,
        )

    @mcp.tool()
    async def db_get_tasks(
        project_name: str | None = None,
        employee_name: str | None = None,
        employee_id: str | None = None,
        task_status: str | None = None,
    ) -> dict[str, Any]:
        """Query read-only project task records matching optional filters."""
        return await asyncio.to_thread(
            executor.get_tasks,
            project_name=project_name,
            employee_name=employee_name,
            employee_id=employee_id,
            task_status=task_status,
        )

    @mcp.tool()
    async def db_get_department_info(
        department_name: str | None = None,
    ) -> dict[str, Any]:
        """Query read-only department summary records matching optional department name."""
        return await asyncio.to_thread(
            executor.get_department_info,
            department_name=department_name,
        )

    return mcp


def build_executor_from_env() -> DatabaseQueryExecutor:
    """Build DatabaseQueryExecutor strictly from validated runtime environment variables."""
    if os.environ.get("NEON_ADMIN_DATABASE_URL"):
        raise ValueError(
            "NEON_ADMIN_DATABASE_URL is strictly for provisioning and must never reach database_server."
        )
    dsn = os.environ.get("MCP_DATABASE_URL", "")
    statement_timeout_ms = int(os.environ.get("MCP_DB_STATEMENT_TIMEOUT_MS", "5000"))
    max_rows = int(os.environ.get("MCP_DB_MAX_ROWS", "50"))
    min_size = int(os.environ.get("MCP_DB_POOL_MIN_SIZE", "1"))
    max_size = int(os.environ.get("MCP_DB_POOL_MAX_SIZE", "5"))
    acquire_timeout_seconds = float(os.environ.get("MCP_DB_ACQUIRE_TIMEOUT_SECONDS", "10.0"))
    return DatabaseQueryExecutor(
        dsn=dsn,
        statement_timeout_ms=statement_timeout_ms,
        max_rows=max_rows,
        min_size=min_size,
        max_size=max_size,
        acquire_timeout_seconds=acquire_timeout_seconds,
    )


def main() -> None:
    """Entrypoint for running the read-only Neon PostgreSQL MCP server over stdio."""
    from app.utils.logging import configure_mcp_subprocess_logging

    configure_mcp_subprocess_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    executor = build_executor_from_env()
    server = create_database_mcp_server(executor)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
