# Model Context Protocol (MCP) Reference

All external data access in **Intent-Based AI Chatbot with MCP** runs across explicit stdio JSON-RPC boundaries managed by [client.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/client.py) and wired in [runtime.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/runtime.py) using the official `mcp` Python SDK (`Client`, `StdioServerParameters`).

---

## 1. Security & Runtime Architecture

- **Process isolation:** Each MCP server runs as a dedicated child process via `sys.executable -m app.mcp.servers.<server>` using `get_default_environment()` plus explicitly allowlisted `MCPServerConfig.env` keys (`SecretStr` unwrapped only at subprocess launch).
- **Strict stderr diagnostics:** Every server configures `log_level="WARNING"` and writes operational logs to `stderr`, keeping `stdout` strictly reserved for JSON-RPC messages.
- **No write tools:** `MCPClientManager` enforces `allow_writes=False`, and `build_default_mcp_allowlist()` in [policy.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/policy.py) allows only the `7` read-only tools listed below.
- **Per-server actor serialization & backpressure:** Each server is owned by a single `_MCPServerActor` task handling `asyncio.Queue` commands (`_CallCommand`, `_ReconnectCommand`, `_PingCommand`, `_CheckPoolCommand`, `_StopCommand`) bounded at `MCP_MAX_PENDING_CALLS_PER_SERVER=32` (`MCPBackpressureError` -> HTTP `503` + `Retry-After: 2`).
- **Argument & result safety:** Outbound arguments are validated against MCP tool JSON schemas before transport; returned text/errors pass through credential redaction (`_sanitize_error_detail`).

---

## 2. Server Inventory & Allowlisted Tools

### A. `database_server` ([database_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/database_server.py))

Read-only Neon PostgreSQL query server operating strictly under the `intent_readonly` database role (`SELECT`-only). Startup fails fast if `NEON_ADMIN_DATABASE_URL` is present in its environment or matches `MCP_DATABASE_URL`.

| Tool Name | Operation / Permission | Parameters | Description |
|---|---|---|---|
| `db_get_employee_details` | `read` / `db:read` | `employee_name?: str`, `employee_id?: str` | Fetches matching employee profile records (name, ID, role, department, email). |
| `db_get_projects` | `read` / `db:read` | `employee_name?: str`, `employee_id?: str`, `project_name?: str`, `project_status?: str`, `department_name?: str` | Fetches project assignments filtered by owner, project, status, or department. |
| `db_get_tasks` | `read` / `db:read` | `project_name?: str`, `employee_name?: str`, `employee_id?: str`, `task_status?: str` | Fetches project tasks filtered by project, assignee, or task status. |
| `db_get_department_info` | `read` / `db:read` | `department_name?: str` | Fetches department summaries and lead metadata. |

- **Resource:** `internal://readiness/pool` — Internal pool probe invoked only by `MCPClientManager.check_database_readiness()` during `/health/ready`; never exposed as an LLM tool.
- **SQL & Pool Controls:** Enforces TLS (`sslmode=require`), read-only session parameters, parameterized SQL, `MCP_DB_STATEMENT_TIMEOUT_MS=5000`, `MCP_DB_MAX_ROWS=50`, `MCP_DB_POOL_MIN_SIZE=1`, `MCP_DB_POOL_MAX_SIZE=5` (`3` in `.env.demo.example`), and `MCP_DB_ACQUIRE_TIMEOUT_SECONDS=10.0`.

---

### B. `document_server` ([document_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/document_server.py))

Sandboxed policy document repository server combining filesystem validation with hybrid `pgvector` semantic + PostgreSQL full-text retrieval (or lexical fallback when vector search is disabled).

| Tool Name | Operation / Permission | Parameters | Description |
|---|---|---|---|
| `doc_list_documents` | `read` / `documents:read` | `include_synthetic?: bool` | Lists approved documents available under the configured corpus. |
| `doc_search_documents` | `read` / `documents:read` | `policy_topic?: str`, `document_name?: str`, `search_query?: str`, `top_k?: int`, `include_synthetic?: bool` | Performs hybrid semantic + lexical retrieval returning grounded excerpts with document/chunk citations. |

- **Resource:** `internal://readiness/pool` — Verifies the document server's database pool when vector retrieval is active.
- **Filesystem & Retrieval Controls:** Rejects directory traversal, symlinks, and reparse points across every path segment in `MCP_DOCS_ROOT_DIR`; caps file size (`MCP_DOCS_MAX_FILE_BYTES=262144`), excerpt count (`MCP_DOCS_MAX_EXCERPTS=10`), and pages (`MCP_DOCS_MAX_PAGES=100`); bounds vector candidates (`RETRIEVAL_VECTOR_CANDIDATE_LIMIT=25`) and blends semantic (`0.70`) + lexical (`0.30`) scores.

---

### C. `api_server` ([api_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/api_server.py)) *(Optional)*

Disabled by default in local demonstration mode (`MCP_API_ENABLED=false`). When enabled, connects strictly to one approved HTTPS host/path for customer activity retrieval.

| Tool Name | Operation / Permission | Parameters | Description |
|---|---|---|---|
| `api_get_customer_activity` | `read` / `api:read` | `customer_name?: str`, `customer_id?: str`, `time_period?: str` | Fetches customer profile and recent CRM activity from the allowlisted HTTPS endpoint. |

- **SSRF & HTTP Hardening:** Enforces HTTPS scheme (`MCP_API_BASE_URL`), exact hostname membership in `MCP_API_ALLOWED_HOSTS`, DNS resolution checks blocking private/loopback/link-local/reserved IP ranges before connecting, disabled HTTP redirects, `MCP_API_TIMEOUT_SECONDS=5.0`, `MCP_API_MAX_RESPONSE_BYTES=131072`, and optional `MCP_API_AUTH_TOKEN` bearer header.

---

## 3. Environment Variables Summary

| Group | Key Variables |
|---|---|
| **Lifecycle & Timeouts** | `MCP_ENABLED`, `MCP_STARTUP_TIMEOUT_SECONDS` (`30.0`), `MCP_TOOL_TIMEOUT_SECONDS` (`20.0`), `MCP_MAX_PENDING_CALLS_PER_SERVER` (`32`), `ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION` |
| **Database Server** | `MCP_DATABASE_URL`, `MCP_DB_STATEMENT_TIMEOUT_MS` (`5000`), `MCP_DB_MAX_ROWS` (`50`), `MCP_DB_POOL_MIN_SIZE` (`1`), `MCP_DB_POOL_MAX_SIZE` (`5` default / `3` demo), `MCP_DB_ACQUIRE_TIMEOUT_SECONDS` (`10.0`) |
| **Document Server** | `MCP_DOCS_ROOT_DIR`, `MCP_DOCS_MAX_FILE_BYTES` (`262144`), `MCP_DOCS_MAX_EXCERPTS` (`10`), `MCP_DOCS_MAX_PAGES` (`100`), `RETRIEVAL_SEMANTIC_ENABLED`, `RETRIEVAL_INCLUDE_SYNTHETIC`, `RETRIEVAL_VECTOR_CANDIDATE_LIMIT` (`25`), `RETRIEVAL_SEMANTIC_WEIGHT` (`0.70`), `RETRIEVAL_LEXICAL_WEIGHT` (`0.30`) |
| **API Server (Optional)** | `MCP_API_ENABLED` (`false`), `MCP_API_BASE_URL`, `MCP_API_ALLOWED_HOSTS`, `MCP_API_ENDPOINT_PATH` (`/v1/customers/activity`), `MCP_API_TIMEOUT_SECONDS` (`5.0`), `MCP_API_MAX_RESPONSE_BYTES` (`131072`), `MCP_API_AUTH_TOKEN` |

---

## 4. Failure, Cancellation, and Reconnect Behavior

- **Subprocess or transport failure:** `_MCPServerActor` marks the server unhealthy, drains affected pending futures cleanly without blocking the event loop, and attempts bounded reconnect on subsequent calls or explicit readiness recovery.
- **Cancellation safety:** Cancelling an HTTP request cancels its awaiting future cleanly inside `MCPClientManager.call_tool()` without leaving orphaned subprocess calls or corrupting stdio framing.
- **Partial degradation:** If `api_server` is disabled (`MCP_API_ENABLED=false`), `build_default_skill_registry` adds `"api"` to `skills_disabled` cleanly so `/health/ready` reports `api_server: "disabled"` and overall status remains `"ready"`.
