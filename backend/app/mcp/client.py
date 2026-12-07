from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Callable, Literal

import anyio
import jsonschema
from mcp import Client, StdioServerParameters
from mcp.client.stdio import get_default_environment
from mcp.shared.exceptions import MCPError as SDKMCPError

from app.skills.schemas import ExecutionContext
from app.utils.logging import get_logger, redact_sensitive

from .exceptions import (
    MCPBackpressureError,
    MCPConfigurationError,
    MCPConnectionError,
    MCPMalformedResultError,
    MCPToolExecutionError,
    MCPToolNotFoundError,
    MCPToolTimeoutError,
    MCPToolValidationError,
)
from .policy import MCPToolAllowlist
from .schemas import MCPCallResult, MCPServerConfig, MCPToolDescriptor

logger = get_logger("app.mcp.client")

ClientFactory = Callable[[MCPServerConfig], Any]


def _default_client_factory(config: MCPServerConfig) -> Client:
    """Build a stdio MCP Client with strict environment isolation."""
    subprocess_env = {
        **get_default_environment(),
        **config.resolve_subprocess_env(),
    }
    params = StdioServerParameters(
        command=config.command,
        args=list(config.args),
        env=subprocess_env,
        cwd=config.cwd,
    )
    return Client(params, read_timeout_seconds=config.tool_timeout_seconds)


_INLINE_SECRET_RE = re.compile(
    r"(?i)(?:(api_key|apikey|password|passwd|secret|token|authorization|database_url|connection_string)\s*[:=]\s*[^\s,;\"']+)|(Bearer\s+[^\s,;\"']+)|([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/]+:[^@\s/]+@)"
)


def _sanitize_error_detail(detail: str, config: MCPServerConfig) -> str:
    """Redact configured secret values and common credential patterns from error text."""
    sanitized = _INLINE_SECRET_RE.sub(
        lambda m: f"{m.group(1)}=***REDACTED***" if m.group(1) else (
            "Bearer ***REDACTED***" if m.group(2) else "***REDACTED***@"
        ),
        detail,
    )
    for secret in config.env.values():
        secret_value = secret.get_secret_value()
        if secret_value and secret_value in sanitized:
            sanitized = sanitized.replace(secret_value, "***REDACTED***")
    return sanitized[:500]


@dataclass(slots=True)
class _CallCommand:
    tool_name: str
    arguments: dict[str, Any]
    timeout_seconds: float
    future: asyncio.Future[Any]


@dataclass(slots=True)
class _ReconnectCommand:
    future: asyncio.Future[None]


@dataclass(slots=True)
class _PingCommand:
    future: asyncio.Future[None]


@dataclass(slots=True)
class _CheckPoolCommand:
    timeout_seconds: float
    future: asyncio.Future[Literal["ok", "not_ready", "unavailable"]]


@dataclass(slots=True)
class _StopCommand:
    future: asyncio.Future[None]


_ActorCommand = (
    _CallCommand | _ReconnectCommand | _PingCommand | _CheckPoolCommand | _StopCommand
)


class _MCPServerActor:
    """Single-task owner for one MCP server session lifecycle.

    All AnyIO/MCP context entry and exit happens inside `_run_loop()` so cancel
    scopes are always exited on the exact asyncio task that entered them.
    """

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        client_factory: ClientFactory = _default_client_factory,
        max_pending_calls: int = 32,
    ) -> None:
        self.config = config
        self._client_factory = client_factory
        self._max_pending_calls = max(1, int(max_pending_calls))
        # Reserve small headroom above max_pending_calls so control commands (stop/check) never deadlock.
        self._queue: asyncio.Queue[_ActorCommand] = asyncio.Queue(
            maxsize=self._max_pending_calls + 8
        )
        self._pending_calls: int = 0
        self._task: asyncio.Task[None] | None = None
        self.process_healthy: bool = False
        self.healthy: bool = False
        self.discovered_tools: dict[str, MCPToolDescriptor] = {}
        self.reconnect_attempts: int = 0

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            raise MCPConfigurationError(f"Actor for MCP server '{self.config.name}' is already running")
        loop = asyncio.get_running_loop()
        ready_future: asyncio.Future[None] = loop.create_future()
        self._task = loop.create_task(
            self._run_loop(ready_future),
            name=f"mcp-actor-{self.config.name}",
        )
        try:
            await ready_future
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        task = self._task
        if task is None:
            self.healthy = False
            return
        if not task.done():
            loop = asyncio.get_running_loop()
            done_future: asyncio.Future[None] = loop.create_future()
            await self._queue.put(_StopCommand(future=done_future))
            try:
                await asyncio.wait_for(done_future, timeout=self.config.shutdown_timeout_seconds)
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            else:
                await task
        else:
            try:
                await task
            except Exception:
                pass
        self._task = None
        self.process_healthy = False
        self.healthy = False

    def get_tool_descriptor(self, tool_name: str) -> MCPToolDescriptor | None:
        return self.discovered_tools.get(tool_name)

    def list_tools(self) -> tuple[MCPToolDescriptor, ...]:
        return tuple(self.discovered_tools[name] for name in sorted(self.discovered_tools))

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_seconds: float,
    ) -> Any:
        self._ensure_running()
        if self._pending_calls >= self._max_pending_calls:
            raise MCPBackpressureError(
                f"MCP server '{self.config.name}' pending request queue is full.",
                server_name=self.config.name,
                tool_name=tool_name,
            )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        cmd = _CallCommand(
            tool_name=tool_name,
            arguments=dict(arguments),
            timeout_seconds=timeout_seconds,
            future=future,
        )
        self._pending_calls += 1
        try:
            self._queue.put_nowait(cmd)
        except asyncio.QueueFull as exc:
            self._pending_calls = max(0, self._pending_calls - 1)
            raise MCPBackpressureError(
                f"MCP server '{self.config.name}' pending request queue is full.",
                server_name=self.config.name,
                tool_name=tool_name,
            ) from exc
        return await future

    async def reconnect(self) -> None:
        self._ensure_running()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        await self._queue.put(_ReconnectCommand(future=future))
        await future

    async def ping(self) -> None:
        self._ensure_running()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        await self._queue.put(_PingCommand(future=future))
        await future

    async def check_pool_readiness(
        self,
        timeout_seconds: float | None = None,
    ) -> Literal["ok", "not_ready", "unavailable"]:
        if self._task is None or self._task.done():
            self.process_healthy = False
            self.healthy = False
            return "unavailable"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Literal["ok", "not_ready", "unavailable"]] = loop.create_future()
        effective_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(self.config.tool_timeout_seconds)
        )
        await self._queue.put(
            _CheckPoolCommand(timeout_seconds=effective_timeout, future=future)
        )
        return await future

    def _ensure_running(self) -> None:
        if self._task is None or self._task.done():
            raise MCPConnectionError(f"MCP server '{self.config.name}' actor is not running")

    async def _discover_tools(self, client: Any) -> dict[str, MCPToolDescriptor]:
        tools_map: dict[str, MCPToolDescriptor] = {}
        cursor: str | None = None
        while True:
            result = await client.list_tools(cursor=cursor) if cursor is not None else await client.list_tools()
            for tool in getattr(result, "tools", ()) or ():
                raw_schema = getattr(tool, "input_schema", None)
                schema_dict = dict(raw_schema) if isinstance(raw_schema, dict) else {"type": "object"}
                descriptor = MCPToolDescriptor(
                    server_name=self.config.name,
                    name=str(tool.name),
                    description=str(getattr(tool, "description", "") or ""),
                    input_schema=schema_dict,
                )
                tools_map[descriptor.name] = descriptor
            next_cursor = getattr(result, "next_cursor", None)
            if not next_cursor:
                break
            cursor = str(next_cursor)
        return tools_map

    async def _run_loop(self, ready_future: asyncio.Future[None]) -> None:
        stack: AsyncExitStack | None = None
        client: Any = None

        async def close_session() -> None:
            nonlocal stack, client
            self.process_healthy = False
            self.healthy = False
            if stack is not None:
                try:
                    await stack.aclose()
                except Exception:
                    pass
                finally:
                    stack = None
                    client = None

        async def open_session() -> None:
            nonlocal stack, client
            await close_session()
            new_stack = AsyncExitStack()
            try:
                raw_client = self._client_factory(self.config)
                entered = await asyncio.wait_for(
                    new_stack.enter_async_context(raw_client),
                    timeout=self.config.startup_timeout_seconds,
                )
                tools_map = await asyncio.wait_for(
                    self._discover_tools(entered),
                    timeout=self.config.startup_timeout_seconds,
                )
            except asyncio.TimeoutError as exc:
                try:
                    await new_stack.aclose()
                except Exception:
                    pass
                raise MCPConnectionError(
                    f"Timed out starting MCP server '{self.config.name}'",
                    server_name=self.config.name,
                ) from exc
            except asyncio.CancelledError:
                try:
                    await new_stack.aclose()
                except Exception:
                    pass
                raise
            except Exception as exc:
                try:
                    await new_stack.aclose()
                except Exception:
                    pass
                detail = _sanitize_error_detail(str(exc), self.config)
                raise MCPConnectionError(
                    f"Failed to start MCP server '{self.config.name}': {type(exc).__name__}: {detail}",
                    server_name=self.config.name,
                ) from exc

            stack = new_stack
            client = entered
            self.discovered_tools = tools_map
            self.process_healthy = True
            self.healthy = True

        try:
            try:
                await open_session()
            except Exception as exc:
                if not ready_future.done():
                    ready_future.set_exception(exc)
                return

            if not ready_future.done():
                ready_future.set_result(None)

            while True:
                cmd = await self._queue.get()
                if isinstance(cmd, _CallCommand):
                    self._pending_calls = max(0, self._pending_calls - 1)
                if isinstance(cmd, _StopCommand):
                    while not self._queue.empty():
                        try:
                            dropped = self._queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if isinstance(dropped, _CallCommand):
                            self._pending_calls = max(0, self._pending_calls - 1)
                        fut = getattr(dropped, "future", None)
                        if fut is not None and not fut.done():
                            fut.set_exception(
                                MCPConnectionError(
                                    f"MCP server '{self.config.name}' is shutting down",
                                    server_name=self.config.name,
                                )
                            )
                    await close_session()
                    if not cmd.future.done():
                        cmd.future.set_result(None)
                    break

                if isinstance(cmd, _ReconnectCommand):
                    self.reconnect_attempts += 1
                    try:
                        await open_session()
                    except Exception as exc:
                        await close_session()
                        if not cmd.future.done():
                            cmd.future.set_exception(exc)
                    else:
                        if not cmd.future.done():
                            cmd.future.set_result(None)
                    continue

                if isinstance(cmd, _CheckPoolCommand):
                    if not self.process_healthy or client is None:
                        self.healthy = False
                        if not cmd.future.done():
                            cmd.future.set_result("unavailable")
                        continue
                    read_fn = getattr(client, "read_resource", None)
                    if read_fn is None:
                        # Mock clients without resources support fall back cleanly to actor health.
                        res_state: Literal["ok", "not_ready", "unavailable"] = (
                            "ok" if self.healthy else "unavailable"
                        )
                        if not cmd.future.done():
                            cmd.future.set_result(res_state)
                        continue
                    probe_task = asyncio.create_task(read_fn("internal://readiness/pool"))
                    try:
                        raw_res = await asyncio.wait_for(
                            probe_task,
                            timeout=cmd.timeout_seconds,
                        )
                    except asyncio.TimeoutError:
                        if not probe_task.done():
                            probe_task.cancel()
                            await asyncio.gather(probe_task, return_exceptions=True)
                        # Keep process alive if stdio hasn't broken, but mark actor/pool unready.
                        self.healthy = False
                        if not cmd.future.done():
                            cmd.future.set_result("not_ready")
                    except asyncio.CancelledError:
                        if not probe_task.done():
                            probe_task.cancel()
                            await asyncio.gather(probe_task, return_exceptions=True)
                        if not cmd.future.done():
                            cmd.future.set_result("unavailable")
                        raise
                    except (
                        OSError,
                        EOFError,
                        ConnectionError,
                        anyio.BrokenResourceError,
                        anyio.ClosedResourceError,
                        anyio.EndOfStream,
                    ):
                        await close_session()
                        if not cmd.future.done():
                            cmd.future.set_result("unavailable")
                    except SDKMCPError as exc:
                        code = getattr(getattr(exc, "error", None), "code", None)
                        if code == -32601:  # METHOD_NOT_FOUND on servers without resource support
                            fallback_state: Literal["ok", "not_ready", "unavailable"] = (
                                "ok" if self.healthy else "unavailable"
                            )
                            if not cmd.future.done():
                                cmd.future.set_result(fallback_state)
                        else:
                            self.healthy = False
                            if not cmd.future.done():
                                cmd.future.set_result("unavailable")
                    except Exception:  # noqa: BLE001
                        self.healthy = False
                        if not cmd.future.done():
                            cmd.future.set_result("unavailable")
                    else:
                        parsed_state: Literal["ok", "not_ready", "unavailable"] = "unavailable"
                        contents = getattr(raw_res, "contents", ()) or ()
                        if contents:
                            raw_text = getattr(contents[0], "text", "") or ""
                            try:
                                parsed_json = json.loads(raw_text)
                                candidate = parsed_json.get("status")
                                if candidate in ("ok", "not_ready", "unavailable"):
                                    parsed_state = candidate
                            except ValueError:
                                parsed_state = "unavailable"
                        self.healthy = parsed_state == "ok"
                        if not cmd.future.done():
                            cmd.future.set_result(parsed_state)
                    continue

                if isinstance(cmd, _PingCommand):
                    if not self.healthy or client is None:
                        if not cmd.future.done():
                            cmd.future.set_exception(
                                MCPConnectionError(
                                    f"MCP server '{self.config.name}' is unhealthy",
                                    server_name=self.config.name,
                                )
                            )
                        continue
                    try:
                        list_fn = client.list_tools
                        if "cache_mode" in inspect.signature(list_fn).parameters:
                            probe_coro = list_fn(cache_mode="refresh")
                        else:
                            probe_coro = list_fn()
                        await asyncio.wait_for(
                            probe_coro,
                            timeout=self.config.tool_timeout_seconds,
                        )
                    except asyncio.TimeoutError:
                        await close_session()
                        if not cmd.future.done():
                            cmd.future.set_exception(
                                MCPToolTimeoutError(
                                    f"MCP server '{self.config.name}' ping timed out",
                                    server_name=self.config.name,
                                )
                            )
                    except Exception as exc:
                        await close_session()
                        detail = _sanitize_error_detail(str(exc), self.config)
                        if not cmd.future.done():
                            cmd.future.set_exception(
                                MCPConnectionError(
                                    f"MCP server '{self.config.name}' ping failed: {type(exc).__name__}: {detail}",
                                    server_name=self.config.name,
                                )
                            )
                    else:
                        if not cmd.future.done():
                            cmd.future.set_result(None)
                    continue

                if isinstance(cmd, _CallCommand):
                    if cmd.future.cancelled():
                        continue
                    if not self.healthy or client is None:
                        if not cmd.future.done():
                            cmd.future.set_exception(
                                MCPConnectionError(
                                    f"MCP server '{self.config.name}' is unhealthy",
                                    server_name=self.config.name,
                                    tool_name=cmd.tool_name,
                                )
                            )
                        continue
                    call_task = asyncio.create_task(client.call_tool(cmd.tool_name, cmd.arguments))

                    def _on_caller_done(fut: asyncio.Future[Any]) -> None:
                        if fut.cancelled() and not call_task.done():
                            call_task.cancel()

                    cmd.future.add_done_callback(_on_caller_done)
                    try:
                        raw_result = await asyncio.wait_for(
                            call_task,
                            timeout=cmd.timeout_seconds,
                        )
                    except asyncio.TimeoutError:
                        if not call_task.done():
                            call_task.cancel()
                            await asyncio.gather(call_task, return_exceptions=True)
                        await close_session()
                        if not cmd.future.done():
                            cmd.future.set_exception(
                                MCPToolTimeoutError(
                                    f"MCP tool '{self.config.name}.{cmd.tool_name}' timed out after {cmd.timeout_seconds:.2f}s",
                                    server_name=self.config.name,
                                    tool_name=cmd.tool_name,
                                )
                            )
                    except asyncio.CancelledError:
                        if not call_task.done():
                            call_task.cancel()
                            await asyncio.gather(call_task, return_exceptions=True)
                        await close_session()
                        if cmd.future.cancelled():
                            # Caller canceled this request; keep actor alive cleanly for stop/reconnect.
                            continue
                        if not cmd.future.done():
                            cmd.future.cancel()
                        raise
                    except (
                        OSError,
                        EOFError,
                        ConnectionError,
                        anyio.BrokenResourceError,
                        anyio.ClosedResourceError,
                        anyio.EndOfStream,
                        Exception,
                    ) as exc:
                        await close_session()
                        detail = _sanitize_error_detail(str(exc), self.config)
                        if not cmd.future.done():
                            cmd.future.set_exception(
                                MCPConnectionError(
                                    f"MCP transport error on '{self.config.name}.{cmd.tool_name}': {type(exc).__name__}: {detail}",
                                    server_name=self.config.name,
                                    tool_name=cmd.tool_name,
                                )
                            )
                    else:
                        if not cmd.future.done():
                            cmd.future.set_result(raw_result)
                    finally:
                        cmd.future.remove_done_callback(_on_caller_done)
        finally:
            await close_session()


class MCPClientManager:
    """Manages lifecycle, allowlist policy, schema validation, and tool calls across MCP servers."""

    def __init__(
        self,
        *,
        servers: dict[str, MCPServerConfig] | list[MCPServerConfig],
        allowlist: MCPToolAllowlist,
        allow_writes: bool = False,
        client_factory: ClientFactory | None = None,
        max_concurrent_startups: int = 4,
        max_pending_calls_per_server: int = 32,
        readiness_cache_ttl_seconds: float = 2.0,
        readiness_failure_cache_ttl_seconds: float = 0.5,
    ) -> None:
        server_map: dict[str, MCPServerConfig] = {}
        items = list(servers.values()) if isinstance(servers, dict) else list(servers)
        for cfg in items:
            if cfg.name in server_map:
                raise MCPConfigurationError(f"Duplicate MCP server config '{cfg.name}'")
            server_map[cfg.name] = cfg

        self._configs = server_map
        self._allowlist = allowlist
        self._allow_writes = allow_writes
        self._client_factory = client_factory or _default_client_factory
        self._max_concurrent_startups = max(1, int(max_concurrent_startups))
        self._max_pending_calls_per_server = max(1, int(max_pending_calls_per_server))
        self._readiness_cache_ttl_seconds = max(0.0, float(readiness_cache_ttl_seconds))
        self._readiness_failure_cache_ttl_seconds = max(
            0.0, float(readiness_failure_cache_ttl_seconds)
        )
        self._readiness_lock: asyncio.Lock | None = None
        self._readiness_lock_loop: asyncio.AbstractEventLoop | None = None
        self._cached_db_readiness: Literal["ok", "not_ready", "unavailable"] | None = None
        self._db_readiness_expires_at: float = 0.0
        self._actors: dict[str, _MCPServerActor] = {
            name: _MCPServerActor(
                cfg,
                client_factory=self._client_factory,
                max_pending_calls=self._max_pending_calls_per_server,
            )
            for name, cfg in server_map.items()
        }
        self._started = False

    async def startup(self) -> None:
        """Start all configured MCP servers concurrently (bounded) with full rollback on error."""
        if self._started:
            return
        names = sorted(self._actors)
        if not names:
            self._started = True
            return

        semaphore = asyncio.Semaphore(self._max_concurrent_startups)

        async def _start_one(actor: _MCPServerActor) -> None:
            async with semaphore:
                await actor.start()

        results = await asyncio.gather(
            *(_start_one(self._actors[name]) for name in names),
            return_exceptions=True,
        )

        started_actors: list[_MCPServerActor] = []
        first_error: BaseException | None = None
        for name, outcome in zip(names, results, strict=True):
            actor = self._actors[name]
            if isinstance(outcome, BaseException):
                if first_error is None:
                    first_error = outcome
            else:
                started_actors.append(actor)
                logger.info(
                    "mcp_server_started",
                    extra={
                        "server": name,
                        "discovered_tools": len(actor.discovered_tools),
                    },
                )

        if first_error is not None:
            if started_actors:
                await asyncio.gather(
                    *(actor.stop() for actor in reversed(started_actors)),
                    return_exceptions=True,
                )
            raise first_error
        self._started = True

    async def shutdown(self) -> None:
        """Gracefully close all running MCP server sessions and subprocesses concurrently."""
        names = sorted(self._actors, reverse=True)
        if names:
            results = await asyncio.gather(
                *(self._actors[name].stop() for name in names),
                return_exceptions=True,
            )
            for name, outcome in zip(names, results, strict=True):
                if isinstance(outcome, Exception):
                    detail = _sanitize_error_detail(str(outcome), self._configs[name])
                    logger.warning(
                        "mcp_server_shutdown_error",
                        extra={"server": name, "error": detail},
                    )
        self._started = False
        self._cached_db_readiness = None
        self._db_readiness_expires_at = 0.0

    def get_process_health(self) -> dict[str, bool]:
        """Return whether each MCP server subprocess session is initialized and running."""
        return {name: self._actors[name].process_healthy for name in sorted(self._actors)}

    def get_server_health(self) -> dict[str, bool]:
        """Return live health state per configured server (process + verified pool readiness)."""
        return {name: self._actors[name].healthy for name in sorted(self._actors)}

    def _get_readiness_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._readiness_lock is None or self._readiness_lock_loop is not loop:
            self._readiness_lock = asyncio.Lock()
            self._readiness_lock_loop = loop
        return self._readiness_lock

    async def check_database_readiness(
        self,
        *,
        timeout_seconds: float | None = None,
        use_cache: bool = True,
    ) -> Literal["ok", "not_ready", "unavailable"]:
        """Check database pool usability directly inside DB-backed MCP subprocesses."""
        if not self._started:
            return "not_ready"

        target_servers = [
            name for name in ("database_server", "document_server") if name in self._actors
        ]
        now = time.monotonic()
        if (
            use_cache
            and self._cached_db_readiness is not None
            and now < self._db_readiness_expires_at
            and (
                self._cached_db_readiness != "ok"
                or all(self._actors[n].healthy for n in target_servers)
            )
        ):
            return self._cached_db_readiness

        async with self._get_readiness_lock():
            now_locked = time.monotonic()
            if (
                use_cache
                and self._cached_db_readiness is not None
                and now_locked < self._db_readiness_expires_at
                and (
                    self._cached_db_readiness != "ok"
                    or all(self._actors[n].healthy for n in target_servers)
                )
            ):
                return self._cached_db_readiness

            if not target_servers or "database_server" not in self._actors:
                state: Literal["ok", "not_ready", "unavailable"] = "unavailable"
            else:
                outcomes = await asyncio.gather(
                    *(
                        self._actors[name].check_pool_readiness(timeout_seconds=timeout_seconds)
                        for name in target_servers
                    )
                )
                if "unavailable" in outcomes:
                    state = "unavailable"
                elif "not_ready" in outcomes:
                    state = "not_ready"
                else:
                    state = "ok"

            ttl = (
                self._readiness_cache_ttl_seconds
                if state == "ok"
                else self._readiness_failure_cache_ttl_seconds
            )
            self._cached_db_readiness = state
            self._db_readiness_expires_at = time.monotonic() + ttl
            return state

    def get_reconnect_counts(self) -> dict[str, int]:
        """Return number of reconnect attempts performed per server."""
        return {name: self._actors[name].reconnect_attempts for name in sorted(self._actors)}

    def list_discovered_tools(self) -> dict[str, tuple[MCPToolDescriptor, ...]]:
        """Return discovered tool descriptors grouped by server name."""
        return {
            name: self._actors[name].list_tools()
            for name in sorted(self._actors)
        }

    async def ping_server(self, server_name: str) -> bool:
        """Send an MCP ping to a running server; returns False if unhealthy or failed."""
        if not self._started:
            raise MCPConfigurationError("MCPClientManager has not been started")
        actor = self._actors.get(server_name)
        if actor is None:
            raise MCPConfigurationError(f"MCP server '{server_name}' is not configured")
        try:
            if server_name in {"database_server", "document_server"}:
                state = await actor.check_pool_readiness()
                return state == "ok"
            await actor.ping()
            return True
        except Exception:
            return False

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        context: ExecutionContext,
        *,
        timeout_seconds: float | None = None,
    ) -> MCPCallResult:
        """Authorize, validate, and execute an MCP tool call with bounded 1-shot recovery."""
        started_at = time.perf_counter()

        entry = self._allowlist.authorize(
            server_name,
            tool_name,
            context,
            allow_writes=self._allow_writes,
        )

        if not self._started:
            raise MCPConfigurationError("MCPClientManager has not been started")

        actor = self._actors.get(server_name)
        if actor is None:
            raise MCPConfigurationError(f"MCP server '{server_name}' is not configured")

        if timeout_seconds is not None and timeout_seconds <= 0:
            raise MCPToolValidationError("timeout_seconds must be positive")
        effective_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else actor.config.tool_timeout_seconds
        )

        descriptor = actor.get_tool_descriptor(tool_name)
        if descriptor is None and actor.healthy:
            raise MCPToolNotFoundError(
                f"Allowlisted MCP tool '{server_name}.{tool_name}' is not exposed by server '{server_name}'"
            )

        if descriptor is not None:
            self._validate_arguments(server_name, tool_name, arguments, descriptor.input_schema, actor.config)

        raw_result: Any
        if not actor.healthy:
            if entry.access_mode != "read":
                raise MCPConnectionError(f"MCP server '{server_name}' is unhealthy")
            raw_result = await self._reconnect_and_retry(
                actor=actor,
                server_name=server_name,
                tool_name=tool_name,
                arguments=arguments,
                timeout_seconds=effective_timeout,
                context=context,
            )
        else:
            try:
                raw_result = await actor.call_tool(tool_name, arguments, effective_timeout)
            except (MCPConnectionError, MCPToolTimeoutError):
                if entry.access_mode != "read":
                    raise
                raw_result = await self._reconnect_and_retry(
                    actor=actor,
                    server_name=server_name,
                    tool_name=tool_name,
                    arguments=arguments,
                    timeout_seconds=effective_timeout,
                    context=context,
                )

        payload = self._extract_payload(
            raw_result=raw_result,
            server_name=server_name,
            tool_name=tool_name,
            max_payload_bytes=entry.max_payload_bytes,
            config=actor.config,
        )
        latency_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
        logger.info(
            "mcp_tool_call_completed",
            extra={
                "request_id": context.request_id,
                "server": server_name,
                "tool": tool_name,
                "access_mode": entry.access_mode,
                "latency_ms": latency_ms,
            },
        )
        return MCPCallResult(
            server_name=server_name,
            tool_name=tool_name,
            access_mode=entry.access_mode,
            data=payload,
            latency_ms=latency_ms,
        )

    async def _reconnect_and_retry(
        self,
        *,
        actor: _MCPServerActor,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_seconds: float,
        context: ExecutionContext,
    ) -> Any:
        logger.warning(
            "mcp_server_reconnecting",
            extra={
                "request_id": context.request_id,
                "server": server_name,
                "tool": tool_name,
            },
        )
        await actor.reconnect()
        descriptor = actor.get_tool_descriptor(tool_name)
        if descriptor is None:
            raise MCPToolNotFoundError(
                f"Allowlisted MCP tool '{server_name}.{tool_name}' is not exposed by server '{server_name}'"
            )
        self._validate_arguments(server_name, tool_name, arguments, descriptor.input_schema, actor.config)
        return await actor.call_tool(tool_name, arguments, timeout_seconds)

    def _validate_arguments(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        input_schema: dict[str, Any],
        config: MCPServerConfig,
    ) -> None:
        if not isinstance(arguments, dict):
            raise MCPToolValidationError(
                f"Arguments for '{server_name}.{tool_name}' must be a dict"
            )
        try:
            jsonschema.validate(instance=arguments, schema=input_schema)
        except (jsonschema.ValidationError, jsonschema.SchemaError) as exc:
            detail = _sanitize_error_detail(exc.message, config)
            raise MCPToolValidationError(
                f"Invalid arguments for '{server_name}.{tool_name}': {detail}",
                server_name=server_name,
                tool_name=tool_name,
            ) from exc

    def _extract_payload(
        self,
        *,
        raw_result: Any,
        server_name: str,
        tool_name: str,
        max_payload_bytes: int,
        config: MCPServerConfig,
    ) -> dict[str, Any]:
        is_error = bool(getattr(raw_result, "is_error", False))
        content_blocks = getattr(raw_result, "content", None) or []

        if is_error:
            text_parts = [
                str(getattr(block, "text", ""))
                for block in content_blocks
                if getattr(block, "text", None)
            ]
            raw_msg = " ".join(text_parts).strip() or "Unknown MCP tool error"
            safe_msg = _sanitize_error_detail(raw_msg, config)
            raise MCPToolExecutionError(
                f"MCP tool '{server_name}.{tool_name}' returned error: {safe_msg}"
            )

        structured = getattr(raw_result, "structured_content", None)
        if structured is not None:
            if not isinstance(structured, dict):
                raise MCPMalformedResultError(
                    f"MCP tool '{server_name}.{tool_name}' structured_content must be a JSON object"
                )
            encoded = json.dumps(structured, separators=(",", ":")).encode("utf-8")
            if len(encoded) > max_payload_bytes:
                raise MCPMalformedResultError(
                    f"MCP tool '{server_name}.{tool_name}' payload exceeded {max_payload_bytes} bytes"
                )
            return dict(structured)

        text_parts = [
            str(block.text)
            for block in content_blocks
            if getattr(block, "text", None) is not None
        ]
        if not text_parts:
            raise MCPMalformedResultError(
                f"MCP tool '{server_name}.{tool_name}' returned no structured_content or text payload"
            )

        raw_text = "\n".join(text_parts) if len(text_parts) > 1 else text_parts[0]
        if len(raw_text.encode("utf-8")) > max_payload_bytes:
            raise MCPMalformedResultError(
                f"MCP tool '{server_name}.{tool_name}' payload exceeded {max_payload_bytes} bytes"
            )

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise MCPMalformedResultError(
                f"MCP tool '{server_name}.{tool_name}' returned non-JSON text payload",
                server_name=server_name,
                tool_name=tool_name,
            ) from exc

        if not isinstance(parsed, dict):
            raise MCPMalformedResultError(
                f"MCP tool '{server_name}.{tool_name}' JSON payload must be an object"
            )
        return parsed
