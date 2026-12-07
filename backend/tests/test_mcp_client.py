from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.mcp import (
    MCPClientManager,
    MCPConfigurationError,
    MCPConnectionError,
    MCPMalformedResultError,
    MCPServerConfig,
    MCPToolAllowlist,
    MCPToolExecutionError,
    MCPToolNotAllowedError,
    MCPToolNotFoundError,
    MCPToolPolicyEntry,
    MCPToolTimeoutError,
    MCPToolValidationError,
    build_default_mcp_allowlist,
)
from app.skills.schemas import ExecutionContext


def _ctx(permissions: list[str] | tuple[str, ...] = ("db:read", "api:read", "documents:read")) -> ExecutionContext:
    return ExecutionContext(request_id="req-mcp-test", granted_permissions=frozenset(permissions))


def _write_server_script(tmp_path: Path, filename: str, body: str) -> Path:
    script = tmp_path / filename
    script.write_text(body, encoding="utf-8")
    return script


class _FakeToolDef:
    def __init__(self, name: str, input_schema: dict[str, Any], description: str = "") -> None:
        self.name = name
        self.input_schema = input_schema
        self.description = description


class _FakeTextBlock:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _FakeCallToolResult:
    def __init__(
        self,
        *,
        content: list[Any] | None = None,
        structured_content: dict[str, Any] | None = None,
        is_error: bool = False,
    ) -> None:
        self.content = content or []
        self.structured_content = structured_content
        self.is_error = is_error


class _FakeClient:
    def __init__(
        self,
        tools: list[_FakeToolDef],
        call_handler: Any,
    ) -> None:
        self._tools = tools
        self._call_handler = call_handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def list_tools(self, cursor: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(tools=self._tools, next_cursor=None)

    async def send_ping(self) -> SimpleNamespace:
        return SimpleNamespace()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return await self._call_handler(name, arguments)


class TestMCPToolAllowlist:
    def test_default_allowlist_is_read_only(self) -> None:
        allowlist = build_default_mcp_allowlist()
        entries = allowlist.list_entries()
        assert len(entries) == 7
        assert all(entry.access_mode == "read" for entry in entries)
        assert allowlist.is_allowed("database_server", "db_get_tasks")
        assert allowlist.is_allowed("api_server", "api_get_customer_activity")
        assert allowlist.is_allowed("document_server", "doc_search_documents")

    def test_rejects_unlisted_write_and_missing_permission(self) -> None:
        allowlist = MCPToolAllowlist()
        allowlist.register(
            MCPToolPolicyEntry(
                server_name="db",
                tool_name="read_rows",
                access_mode="read",
                required_permission="db:read",
            )
        )
        allowlist.register(
            MCPToolPolicyEntry(
                server_name="db",
                tool_name="write_rows",
                access_mode="write",
                required_permission="db:write",
            )
        )

        with pytest.raises(MCPToolNotAllowedError):
            allowlist.authorize("db", "unlisted_tool", _ctx(["db:read"]))

        with pytest.raises(MCPToolNotAllowedError):
            allowlist.authorize("db", "write_rows", _ctx(["db:read", "db:write"]), allow_writes=False)

        with pytest.raises(MCPToolNotAllowedError):
            allowlist.authorize("db", "read_rows", _ctx(["api:read"]))

        entry = allowlist.authorize("db", "read_rows", _ctx(["db:read"]))
        assert entry.tool_name == "read_rows"

    def test_rejects_wildcard_and_duplicates(self) -> None:
        allowlist = MCPToolAllowlist()
        with pytest.raises(ValidationError):
            MCPToolPolicyEntry(
                server_name="db",
                tool_name="*",
                access_mode="read",
                required_permission="db:read",
            )
        entry = MCPToolPolicyEntry(
            server_name="db",
            tool_name="get_one",
            access_mode="read",
            required_permission="db:read",
        )
        allowlist.register(entry)
        with pytest.raises(ValueError):
            allowlist.register(entry)


class TestMCPValidationAndPayloads:
    def test_rejects_discovered_but_unallowlisted_tool_and_invalid_schema(self) -> None:
        async def _run() -> None:
            fake_client = _FakeClient(
                tools=[
                    _FakeToolDef(
                        "allowed_read",
                        {
                            "type": "object",
                            "properties": {"emp_id": {"type": "string", "minLength": 1}},
                            "required": ["emp_id"],
                            "additionalProperties": False,
                        },
                    ),
                    _FakeToolDef("secret_admin_tool", {"type": "object"}),
                ],
                call_handler=self._ok_handler,
            )
            allowlist = MCPToolAllowlist()
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="srv",
                    tool_name="allowed_read",
                    access_mode="read",
                    required_permission="db:read",
                    max_payload_bytes=1024,
                )
            )
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="srv",
                    tool_name="missing_on_server",
                    access_mode="read",
                    required_permission="db:read",
                )
            )
            config = MCPServerConfig(name="srv", command="fake-python")
            manager = MCPClientManager(
                servers=[config],
                allowlist=allowlist,
                client_factory=lambda _cfg: fake_client,
            )
            await manager.startup()
            try:
                # Discovered on server but absent from allowlist
                with pytest.raises(MCPToolNotAllowedError):
                    await manager.call_tool("srv", "secret_admin_tool", {}, _ctx())

                # Allowlisted but missing on server
                with pytest.raises(MCPToolNotFoundError):
                    await manager.call_tool("srv", "missing_on_server", {}, _ctx())

                # Invalid schema args fail BEFORE transport call
                with pytest.raises(MCPToolValidationError):
                    await manager.call_tool("srv", "allowed_read", {"wrong": 1}, _ctx())
                assert fake_client.calls == []

                # Valid call works with structured_content
                res = await manager.call_tool("srv", "allowed_read", {"emp_id": "E001"}, _ctx())
                assert res.data == {"emp_id": "E001", "status": "ok"}
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    @staticmethod
    async def _ok_handler(name: str, arguments: dict[str, Any]) -> _FakeCallToolResult:
        return _FakeCallToolResult(structured_content={"emp_id": arguments["emp_id"], "status": "ok"})

    def test_handles_tool_errors_malformed_json_and_oversized_payloads(self) -> None:
        async def _run() -> None:
            responses: list[Any] = [
                _FakeCallToolResult(
                    is_error=True,
                    content=[_FakeTextBlock("Failure with token=supersecret123 and secret_val")],
                ),
                _FakeCallToolResult(content=[_FakeTextBlock("not valid json")]),
                _FakeCallToolResult(structured_content={"blob": "x" * 1500}),
                _FakeCallToolResult(content=[_FakeTextBlock('{"ok": true, "mode": "text"}')]),
            ]

            async def _next_handler(_name: str, _arguments: dict[str, Any]) -> Any:
                return responses.pop(0)

            fake_client = _FakeClient(
                tools=[_FakeToolDef("t", {"type": "object"})],
                call_handler=_next_handler,
            )
            allowlist = MCPToolAllowlist()
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="srv",
                    tool_name="t",
                    access_mode="read",
                    required_permission="db:read",
                    max_payload_bytes=1024,
                )
            )
            config = MCPServerConfig(
                name="srv",
                command="fake",
                env={"API_TOKEN": SecretStr("super_secret_env_value")},
            )
            assert "super_secret_env_value" not in repr(config)

            manager = MCPClientManager(
                servers=[config],
                allowlist=allowlist,
                client_factory=lambda _cfg: fake_client,
            )
            await manager.startup()
            try:
                with pytest.raises(MCPToolExecutionError) as err_exc:
                    await manager.call_tool("srv", "t", {}, _ctx())
                assert "supersecret123" not in str(err_exc.value)

                with pytest.raises(MCPMalformedResultError):
                    await manager.call_tool("srv", "t", {}, _ctx())

                with pytest.raises(MCPMalformedResultError):
                    await manager.call_tool("srv", "t", {}, _ctx())

                ok = await manager.call_tool("srv", "t", {}, _ctx())
                assert ok.data == {"ok": True, "mode": "text"}
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    def test_timeout_and_caller_cancellation(self) -> None:
        async def _run() -> None:
            async def _slow_handler(_name: str, _arguments: dict[str, Any]) -> Any:
                await asyncio.sleep(5.0)
                return _FakeCallToolResult(structured_content={"ok": True})

            allowlist = MCPToolAllowlist()
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="srv",
                    tool_name="slow",
                    access_mode="write",
                    required_permission="db:write",
                )
            )
            config = MCPServerConfig(name="srv", command="fake", tool_timeout_seconds=0.1)
            manager = MCPClientManager(
                servers=[config],
                allowlist=allowlist,
                allow_writes=True,
                client_factory=lambda _cfg: _FakeClient(
                    tools=[_FakeToolDef("slow", {"type": "object"})],
                    call_handler=_slow_handler,
                ),
            )
            await manager.startup()
            try:
                with pytest.raises(MCPToolTimeoutError):
                    await manager.call_tool("srv", "slow", {}, _ctx(["db:write"]), timeout_seconds=0.05)
                # Non-idempotent write must NOT reconnect automatically on timeout
                assert manager.get_reconnect_counts()["srv"] == 0
                assert manager.get_server_health()["srv"] is False
            finally:
                await manager.shutdown()

            # Verify caller cancellation propagates CancelledError cleanly
            started = asyncio.Event()

            async def _cancellable_handler(_name: str, _arguments: dict[str, Any]) -> Any:
                started.set()
                await asyncio.sleep(5.0)
                return _FakeCallToolResult(structured_content={"ok": True})

            manager2 = MCPClientManager(
                servers=[MCPServerConfig(name="srv", command="fake", tool_timeout_seconds=5.0)],
                allowlist=allowlist,
                allow_writes=True,
                client_factory=lambda _cfg: _FakeClient(
                    tools=[_FakeToolDef("slow", {"type": "object"})],
                    call_handler=_cancellable_handler,
                ),
            )
            await manager2.startup()
            try:
                task = asyncio.create_task(manager2.call_tool("srv", "slow", {}, _ctx(["db:write"])))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                await manager2.shutdown()

        asyncio.run(_run())


class TestStdioMCPServersAndCrashRecovery:
    def test_concurrent_real_stdio_servers_and_env_isolation(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _run() -> None:
            monkeypatch.setenv("PARENT_SECRET_SHOULD_NOT_LEAK", "do-not-expose-me")
            script_a = _write_server_script(
                tmp_path,
                "server_a.py",
                """
import os
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("alpha")

@mcp.tool()
def inspect_alpha(label: str) -> dict:
    return {
        "server": "alpha",
        "label": label,
        "has_configured_secret": os.environ.get("ALPHA_SECRET") == "alpha-only-secret",
        "leaked_parent": "PARENT_SECRET_SHOULD_NOT_LEAK" in os.environ,
    }

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
            )
            script_b = _write_server_script(
                tmp_path,
                "server_b.py",
                """
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("beta")

@mcp.tool()
def echo_beta(value: int) -> dict:
    return {"server": "beta", "doubled": value * 2}

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
            )

            allowlist = MCPToolAllowlist()
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="alpha",
                    tool_name="inspect_alpha",
                    access_mode="read",
                    required_permission="db:read",
                )
            )
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="beta",
                    tool_name="echo_beta",
                    access_mode="read",
                    required_permission="api:read",
                )
            )

            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="alpha",
                        command=sys.executable,
                        args=(str(script_a),),
                        env={"ALPHA_SECRET": SecretStr("alpha-only-secret")},
                    ),
                    MCPServerConfig(
                        name="beta",
                        command=sys.executable,
                        args=(str(script_b),),
                    ),
                ],
                allowlist=allowlist,
            )
            await manager.startup()
            try:
                assert manager.get_server_health() == {"alpha": True, "beta": True}
                res_a, res_b = await asyncio.gather(
                    manager.call_tool("alpha", "inspect_alpha", {"label": "one"}, _ctx()),
                    manager.call_tool("beta", "echo_beta", {"value": 21}, _ctx()),
                )
                assert res_a.data == {
                    "server": "alpha",
                    "label": "one",
                    "has_configured_secret": True,
                    "leaked_parent": False,
                }
                assert res_b.data == {"server": "beta", "doubled": 42}
                assert await manager.ping_server("alpha") is True
                assert await manager.ping_server("beta") is True
            finally:
                await manager.shutdown()
            assert manager.get_server_health() == {"alpha": False, "beta": False}

        asyncio.run(_run())

    def test_deliberate_permanent_server_termination_and_sibling_isolation(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def _run() -> None:
            secret_val = "SECRET-CREDENTIAL-998877"
            crash_script = _write_server_script(
                tmp_path,
                "crash_always.py",
                """
import os
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("crash_server")

@mcp.tool()
def crash_now(item: str) -> dict:
    os._exit(1)

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
            )
            healthy_script = _write_server_script(
                tmp_path,
                "healthy_peer.py",
                """
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("healthy_server")

@mcp.tool()
def ping_data(key: str) -> dict:
    return {"healthy": True, "key": key}

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
            )

            allowlist = MCPToolAllowlist()
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="crash_server",
                    tool_name="crash_now",
                    access_mode="read",
                    required_permission="db:read",
                )
            )
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="healthy_server",
                    tool_name="ping_data",
                    access_mode="read",
                    required_permission="api:read",
                )
            )

            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="crash_server",
                        command=sys.executable,
                        args=(str(crash_script),),
                        env={"DB_PASSWORD": SecretStr(secret_val)},
                    ),
                    MCPServerConfig(
                        name="healthy_server",
                        command=sys.executable,
                        args=(str(healthy_script),),
                    ),
                ],
                allowlist=allowlist,
            )

            with caplog.at_level(logging.INFO, logger="app.mcp.client"):
                await manager.startup()
                try:
                    with pytest.raises(MCPConnectionError) as exc_info:
                        await manager.call_tool("crash_server", "crash_now", {"item": "x"}, _ctx())

                    # Verify failure detection, unhealthy status, bounded 1 reconnect, and no credential leakage
                    assert secret_val not in str(exc_info.value)
                    assert manager.get_server_health()["crash_server"] is False
                    assert manager.get_reconnect_counts()["crash_server"] == 1

                    # Sibling healthy server continues operating unaffected
                    assert manager.get_server_health()["healthy_server"] is True
                    peer_res = await manager.call_tool("healthy_server", "ping_data", {"key": "ok"}, _ctx())
                    assert peer_res.data == {"healthy": True, "key": "ok"}
                finally:
                    await manager.shutdown()

            combined_logs = "\n".join(record.getMessage() for record in caplog.records)
            assert secret_val not in combined_logs

        asyncio.run(_run())

    def test_transient_server_termination_recovers_with_single_reconnect(
        self,
        tmp_path: Path,
    ) -> None:
        async def _run() -> None:
            marker_path = tmp_path / "crashed_once.marker"
            flaky_script = _write_server_script(
                tmp_path,
                "crash_once.py",
                f"""
import os
from pathlib import Path
from mcp.server.mcpserver import MCPServer

MARKER = Path({str(marker_path)!r})
mcp = MCPServer("flaky_server")

@mcp.tool()
def read_status(target: str) -> dict:
    if not MARKER.exists():
        MARKER.write_text("1", encoding="utf-8")
        os._exit(1)
    return {{"recovered": True, "target": target}}

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
            )

            allowlist = MCPToolAllowlist()
            allowlist.register(
                MCPToolPolicyEntry(
                    server_name="flaky_server",
                    tool_name="read_status",
                    access_mode="read",
                    required_permission="db:read",
                )
            )

            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="flaky_server",
                        command=sys.executable,
                        args=(str(flaky_script),),
                    )
                ],
                allowlist=allowlist,
            )
            await manager.startup()
            try:
                result = await manager.call_tool("flaky_server", "read_status", {"target": "prod"}, _ctx())
                assert result.data == {"recovered": True, "target": "prod"}
                assert manager.get_reconnect_counts()["flaky_server"] == 1
                assert manager.get_server_health()["flaky_server"] is True
            finally:
                await manager.shutdown()

        asyncio.run(_run())
