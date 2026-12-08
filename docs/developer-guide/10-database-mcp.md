# 10 — Database MCP

> **Goal:** Understand how `database_server.py`, Neon PostgreSQL (`demo-public`), role separation (`intent_readonly`), PgBouncer connection pooling, and transactional read-only SQL guards work together.

---

## 1. Database Retrieval Flow Diagram

```mermaid
flowchart LR
    Skill["DatabaseSkill (db:read)"] --> Prov["MCPDatabaseDataProvider"]
    Prov --> Mgr["MCPClientManager (MCPToolAllowlist + jsonschema)"]
    Mgr -->|"stdio JSON-RPC"| Srv["database_server.py (NEON_ADMIN_DATABASE_URL rejected)"]
    Srv --> Pool["psycopg_pool.ConnectionPool (min=1, max=5/3, prepare_threshold=None)"]
    Pool -->|"Pool Acquire (<= 10s)"| Tx["conn.transaction() -> SET TRANSACTION READ ONLY + set_config('statement_timeout', '5000ms')"]
    Tx --> SQL["Parameterized SELECT + ILIKE ESCAPE '\' + is_synthetic = TRUE + LIMIT <= 50"]
    SQL -->|"TLS sslmode=require (-pooler)"| Neon[("Neon Postgres: departments, employees, projects, tasks")]
```

---

## 2. Database Schema & Synthetic Dataset (`backend/db/schema_and_seed.sql`)

All structured relational tables enforce `is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)`:

| Table | Primary Key | Key Columns | Seeded Synthetic Records (`is_synthetic=TRUE`) |
|---|---|---|---|
| `departments` (`L5-11`) | `department_name` | `head`, `employee_count`, `active_projects_count` | `AI Engineering` (Rohit Sharma), `Platform Engineering` (John Carter), `Enterprise Operations` (Ananya Rao) |
| `employees` (`L13-20`) | `employee_id` | `name`, `role`, `department` (FK), `email` (UNIQUE) | `EMP-101` Rohit Sharma, `EMP-102` John Carter, `EMP-103` Ananya Rao |
| `projects` (`L22-31`) | `project_id` | `project_name` (UNIQUE), `owner_employee`, `owner_employee_id` (FK), `status`, `department` (FK), `deadline` | `PRJ-201` MCP Gateway Rollout (`pending`), `PRJ-202` Guardrails Audit Pipeline (`active`), `PRJ-203` Neon Schema Migration (`pending`), `PRJ-204` CRM Sync Connector (`completed`) |
| `tasks` (`L33-40`) | `task_id` | `title`, `project_name` (FK), `assignee`, `status` | `TSK-301` Define MCP tool allowlist schema (`pending`), `TSK-302` Implement prompt injection filter tests (`in_progress`), `TSK-303` Provision Neon staging branch (`pending`) |

Case-insensitive indexes (`idx_employees_name_lower`, `idx_projects_status_lower`, `idx_projects_department_lower`, `idx_tasks_status_lower`) accelerate `LOWER(...)` and `ILIKE` predicates.

---

## 3. Dual-Role Credential Separation (`provision_neon_db.py` + `runtime.py`)

This project enforces strict separation between **schema migration / seeding** and **live runtime queries**:

1. **Admin Role (`NEON_ADMIN_DATABASE_URL`):** Used *only* by offline CLI scripts ([`backend/scripts/provision_neon_db.py`](../../backend/scripts/provision_neon_db.py) and [`backend/scripts/ingest_documents.py`](../../backend/scripts/ingest_documents.py)). Never added to `backend/.env.demo` or Render runtime config.
   - `provision_neon_db.py` creates tables, seeds data, ensures the runtime role exists with `NOBYPASSRLS`, verifies no inherited admin role memberships (`pg_auth_members`), revokes default privileges (`REVOKE ALL`), and grants strictly **`SELECT`** on approved tables (`departments`, `employees`, `projects`, `tasks`, plus optional document tables).
2. **Runtime Role (`MCP_DATABASE_URL`, e.g., `intent_readonly`):**
   - `build_mcp_server_configs()` (`runtime.py:L37-L44`) aborts startup if `NEON_ADMIN_DATABASE_URL` shares the same DSN or username as `MCP_DATABASE_URL`.
   - `build_executor_from_env()` inside `database_server.py` (`L485-L504`) **actively rejects booting** if `NEON_ADMIN_DATABASE_URL` is even present in subprocess environment variables!

---

## 4. Connection Validation & PgBouncer Compatibility (`database_server.py`)

- **DSN Security Validation (`validate_database_dsn`, `L49-L73`):** Requires `postgresql`/`postgres` scheme, host, username + password, database name, and enforces `sslmode` in `{"require", "verify-ca", "verify-full"}` for all non-local hosts.
- **PgBouncer Transaction Pooling (`prepare_threshold=None`, `L141-L158`):** Neon `-pooler` endpoints use PgBouncer in transaction pooling mode, where PostgreSQL server-side prepared statements break across pooled connections. Setting `prepare_threshold=None` disables psycopg's automatic prepared statements cleanly.
- **Connection Budget Math:** Each backend instance (`--workers 1`) spawns 2 DB-using subprocesses (`database_server` + `document_server`). With `MCP_DB_POOL_MAX_SIZE=2` (Render) or `3` (Docker demo), maximum concurrent Neon connections are strictly bounded (`<= 4` on Render, `<= 6` in Compose).

---

## 5. Inside `_run_readonly_select()` (`database_server.py:L216-L234`)

Every query goes through a single hardened bottleneck:
1. Asserts `sql.lstrip().upper().startswith("SELECT ")` — refusing non-`SELECT` statements in application code too.
2. Acquires a pooled connection cleanly with `timeout=acquire_timeout_seconds` (`10.0s`).
3. Opens `with conn.transaction():`:
   - Executes **`SET TRANSACTION READ ONLY`** (PostgreSQL rejects any `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE` inside the transaction with `ReadOnlySqlTransaction`, verified directly in Stage 10D acceptance checks!).
   - Executes **`SELECT set_config('statement_timeout', %s, true)`** (transaction-local `5000 ms` deadline so slow queries cannot wedge workers).
4. Executes parameterized SQL (`%s` bindings — zero string interpolation of user input; `_normalize_filter` caps strings at `200` chars and `_escape_like` escapes `\`, `%`, `_`).
5. Caps result rows via `cursor.fetchmany(self._max_rows)` (`50` max, even if SQL `LIMIT` were omitted).

---

## 6. Database Retrieval vs. Document Retrieval

| Aspect | Database MCP (`database_server`) | Document MCP (`document_server`) |
|---|---|---|
| **Data Shape** | Structured relational rows (`employees`, `projects`, `tasks`, `departments`) | Unstructured policy files + `document_chunks` (`vector(1536)` + FTS) |
| **Query Semantics** | Exact/normalized filters (`status`, `employee_name`, `department`) | Hybrid semantic (`gemini-embedding-001`) + lexical search (`0.70` / `0.30`) |
| **Outputs & Sources** | Typed domain dicts + `"synthetic_demo_database:<table>"` | Ranked excerpts with offsets + `"synthetic_demo_docs:<file> (<section>) [CHK-...]" ` |

**Next:** [11 — Document MCP](11-document-mcp.md)
