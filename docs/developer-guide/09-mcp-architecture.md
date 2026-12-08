# 09 — MCP Architecture

> **Goal:** Understand what Model Context Protocol (MCP) does in this codebase, how `MCPClientManager` and `_MCPServerActor` manage child subprocesses safely, and how read-only allowlists + backpressure protect the FastAPI event loop.

---

## 1. Why Use MCP Subprocesses Instead of Direct Imports?

Why didn't we just import `psycopg` directly inside `DatabaseSkill`?
1. **Credential Separation:** The parent FastAPI process holds `GEMINI_API_KEY` and HTTP/Turnstile secrets, while `database_server` holds only `MCP_DATABASE_URL` (`intent_readonly`) and pool settings, and `api_server` holds only `MCP_API_AUTH_TOKEN` and allowed HTTPS hosts. Spawning child processes via `mcp.client.stdio.get_default_environment() | config.resolve_subprocess_env()` guarantees a bug in one server does not expose another server's environment variables.
2. **Protocol Standardization (`mcp==2.3.0`):** Every tool exposes a JSON Schema contract (`input_schema`) verified before transport and callable by standard MCP clients.
3. **Failure & Resource Isolation:** Each server owns its own DB pool or `httpx` client and logs solely to `stderr`, keeping `stdout` strictly clean for JSON-RPC frames.

---

## 2. MCP Client-to-Server Communication Diagram

```mermaid
flowchart LR
    Prov["MCP*DataProvider (skills/providers/mcp.py)"] -->|"Read ContextVar ExecutionContext"| Mgr["MCPClientManager (mcp/client.py)"]
    Mgr -->|"1. Authorize (server, tool, perm, allow_writes=False)"| Allow["MCPToolAllowlist (mcp/policy.py)"]
    Allow -->|"2. Lookup descriptor + jsonschema.validate()"| ActorQ["_MCPServerActor._queue (maxsize = max_pending + 8)"]

    ActorQ -->|"Dequeued by dedicated actor task"| ActorLoop["_MCPServerActor._run_loop()"]
    ActorLoop <-->|"AnyIO Stdio JSON-RPC (stdout frames, stderr logs)"| Child["Child OS Process (python -m app.mcp.servers.*)"]

    Child -->|"DB queries"| Neon[("Neon -pooler (intent_readonly)")]
    Child -->|"Docs + pgvector"| Docs["MCP_DOCS_ROOT_DIR :ro + Neon + Gemini Embeddings"]
    Child -.->|"Optional HTTPS"| CRM["Approved CRM Host"]
```

---

## 3. Tools vs. MCP Servers

| Concept | What It Is | Example in This Repo |
|---|---|---|
| **MCP Server** | A long-lived stdio child OS process launched at startup and managed by one `_MCPServerActor` task | `database_server`, `document_server`, `api_server` |
| **MCP Tool** | A named, JSON-Schema-validated RPC function exposed by that server (`MCPToolDescriptor`) | `db_get_projects` on `database_server`, `doc_search_documents` on `document_server` |
| **MCP Resource (Internal)** | Non-tool URI readable by runtime probes | `internal://readiness/pool` (used strictly by `/health/ready`, never an LLM/agent tool!) |

---

## 4. Fail-Closed Policy Allowlist (`backend/app/mcp/policy.py`)

`MCPClientManager` is instantiated in `mcp/runtime.py` (`L188-L202`) with **`allow_writes=False`**. `build_default_mcp_allowlist()` (`policy.py:L73-L120`) authorizes **only these 7 read-only tools**:

| Server | Tool Name | Access Mode | Required Permission |
|---|---|---|---|
| `database_server` | `db_get_employee_details` | `read` | `db:read` |
| `database_server` | `db_get_projects` | `read` | `db:read` |
| `database_server` | `db_get_tasks` | `read` | `db:read` |
| `database_server` | `db_get_department_info` | `read` | `db:read` |
| `document_server` | `doc_search_documents` | `read` | `documents:read` |
| `document_server` | `doc_list_documents` | `read` | `documents:read` |
| `api_server` | `api_get_customer_activity` | `read` | `api:read` |

`MCPToolAllowlist.authorize()` (`policy.py:L35-L70`) checks all 3 gates on **every single call**:
1. `(server_name, tool_name)` is explicitly listed (rejects unknown tools or wildcards).
2. `access_mode == "write"` is rejected when `allow_writes=False`.
3. `entry.required_permission in context.granted_permissions` (checks server `ExecutionContext` independently a second time after `SkillExecutor`).

---

## 5. Inside `_MCPServerActor` & `MCPClientManager` (`backend/app/mcp/client.py`, 1017 lines)

Understanding `_MCPServerActor` (`L108-L587`) is a highlight for technical interviews:

### Why One Dedicated Actor Task Per Server?
The official `mcp` Python SDK uses AnyIO task groups and cancel scopes inside `async with Client(...)`. AnyIO strictly requires that an async context manager's cancel scope is **entered and exited inside the exact same asyncio task**. If arbitrary HTTP request tasks tried to open, share, or close an MCP client directly, concurrent cancellation or timeouts would trigger `RuntimeError: Attempted to exit cancel scope in a different task`.

Solution: Each MCP server gets one long-lived `_MCPServerActor` task running `_run_loop()` (`L277-L587`), owning the `AsyncExitStack` and communicating with request tasks over an `asyncio.Queue` of typed commands:
- `_CallCommand`: Runs `client.call_tool(...)` wrapped in `asyncio.wait_for`. Links `cmd.future` cancellation to `call_task.cancel()` so client disconnect/route timeout cancels the in-flight RPC cleanly without orphan tasks!
- `_PingCommand`: Lists tools (`cache_mode="refresh"`) to verify responsiveness.
- `_CheckPoolCommand`: Reads `internal://readiness/pool` to probe Postgres connection pools for `/health/ready`.
- `_ReconnectCommand`: Tears down dead session and re-spawns child process.
- `_StopCommand`: Drains queued futures with `MCPConnectionError`, closes session cleanly, exits actor loop.

### Backpressure & Control Queue Headroom (`L124`, `L185-L216`)
`self._queue` has `maxsize = max_pending_calls + 8` (`32 + 8 = 40` by default). Why `+ 8`?
- Data calls (`_CallCommand`) reject with **`MCPBackpressureError`** (`HTTP 503` + `Retry-After: 2`) as soon as `self._pending_calls >= max_pending_calls` (`32`).
- Those extra `8` queue slots guarantee `_StopCommand`, `_CheckPoolCommand`, and `_ReconnectCommand` can **always** enqueue without blocking even during 100% call saturation!

### Safe 1-Shot Read-Only Reconnect (`_reconnect_and_retry`, `L806-L927`)
If a read-only server crashed (`os._exit(1)` or broken pipe) or times out (`MCPConnectionError` / `MCPToolTimeoutError`), `MCPClientManager.call_tool()` attempts **at most one** reconnect + retry for read-only calls (`allow_writes` never auto-retried!). If the second attempt fails, it marks the server unhealthy cleanly while sibling MCP servers continue working.

### Payload Limits & Secret Scrubbing (`L59-L71`, `L951-L1017`)
Before transport, `_validate_arguments()` validates args against `descriptor.input_schema` via `jsonschema.validate`. On return, `_extract_payload()` rejects `is_error=True` (scrubbing any `SecretStr` values from `MCPServerConfig.env` via `_sanitize_error_detail`), verifies serialized size `<= entry.max_payload_bytes` (`262,144` bytes), and parses strictly JSON objects (`dict`).

**Next:** [10 — Database MCP](10-database-mcp.md)
