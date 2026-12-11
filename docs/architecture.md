# Architecture Documentation

This document describes the verified runtime architecture of the **Intent-Based AI Chatbot with MCP** across Phases 1–9.

The mock Email Assistant participates in the existing intent/skill execution graph. See [email-assistant.md](email-assistant.md) for workflow details and current limitations.

Update: `draft_email` is now registered in the existing intent catalog and routed to `EmailAssistantSkill` by the standard selector/executor. Recipient and project context is resolved from the shared synthetic `WorkplaceDataset`; see [email-assistant.md](email-assistant.md) for exact supported relations and current limits.

The combined report-and-email intent uses the same metadata-driven DAG: database/document skills feed the existing `ReportGenerationSkill`, whose opaque artifact ID is bound to `EmailAssistantSkill`. No parallel report generator or filesystem-path handoff was added.

The orchestrator includes the email draft result in the existing `AgentChatResponse`; React renders it in the chat timeline and operates through `/api/v1/email`.

## Email Persistence and Identity (Current Production Setup)

Local development uses the SQLite email store. Production can use a separate `EMAIL_DATABASE_URL` PostgreSQL connection that targets the dedicated `email_assistant` schema; the MCP database connection remains read-only. The production branch has an additive schema for drafts, immutable versions, approvals, mock deliveries and audit events. Its restricted `email_app_role` can use and mutate only objects in that schema and cannot create schemas or tables. Reports can use a separate branch-scoped credential and private Neon Object Storage bucket; bytes and owner metadata are stored privately.

The shared `ExecutionContext` now carries a verified principal and authentication state. When Auth0 OIDC settings are present, the API validates JWT signature against cached JWKS and verifies issuer, audience, expiry, issued-at and subject. Email CRUD, approval, mock delivery, history, report artifact reads and downloads use principal ownership. The React frontend uses Auth0 Universal Login, callback and logout handling and retrieves audience-bound bearer tokens through the SDK's in-memory cache.

Production email is guarded by the explicit `EMAIL_PRODUCTION_ENABLED` flag and requires PostgreSQL, private artifact storage and complete OIDC configuration. The Auth0 API/client and Cloudflare Pages production build variables are configured, and Render OIDC settings are saved without deployment. Those settings become active only after a future deployment. Keep production email disabled until the deployed identity, database and artifact flows are verified.

Email lifecycle state currently uses an additive SQLite schema managed by `EmailAssistantService`; the existing Neon MCP server is read-only and is not used for these writes.

---

## 1. High-Level System Architecture

```mermaid
flowchart TB
    User["User Browser"] -->|"HTTPS :8443"| Caddy["Caddy Edge Reverse Proxy"]
    Caddy -->|"Static SPA /*"| Nginx["Nginx Unprivileged Container (:8080)"]
    Caddy -->|"/api/* & /health*"| FastAPI["FastAPI Backend (:8000, 1 Worker)"]

    subgraph BackendProcess["FastAPI Process (backend/app)"]
        MW["ASGI Middleware (RequestContext, CORS, StreamingBodyLimit 32KiB, 500 Sanitizer)"]
        Ctx["get_request_execution_context()"]
        GS["GuardrailsService (Shared Singleton)"]
        Intent["IntentDetector + IntentValidator"]
        Agent["SkillBasedAgent"]
        Selector["SkillSelector + PlanValidator"]
        Executor["SkillExecutor (ContextVar ExecutionContext)"]
        LLM["LLMService (Semaphore=12, Retries)"]
        MCPMgr["MCPClientManager (_MCPServerActor Queues=32)"]

        MW --> Ctx --> Agent
        Agent --> GS
        Agent --> Intent --> LLM
        Agent --> Selector --> Executor
        Agent -->|"Synthesis / Fallback"| LLM
        Executor --> GS
        Executor --> MCPMgr
    end

    MCPMgr -->|"stdio JSON-RPC"| DBMCP["database_server MCP Subprocess"]
    MCPMgr -->|"stdio JSON-RPC"| DocMCP["document_server MCP Subprocess"]
    MCPMgr -.->|"Optional stdio JSON-RPC"| APIMCP["api_server MCP Subprocess"]

    DBMCP -->|"psycopg_pool (1..5, READ ONLY)"| Neon[("Neon PostgreSQL + pgvector")]
    DocMCP -->|"psycopg_pool (1..5, READ ONLY)"| Neon
    DocMCP -->|"DocumentQueryEmbedder (Sem=12)"| Gemini["Google Gemini Developer API"]
    DocMCP -->|"Sandbox Filesystem (:ro)"| DocsDir[("MCP_DOCS_ROOT_DIR")]
    LLM --> Gemini
```

---

## 2. Why Custom Skill-Based Agent Instead of LangGraph

| Criterion | Custom Skill-Based Agent (This Project) | Framework Graph Engine (e.g., LangGraph) |
|---|---|---|
| **Routing Determinism** | `SkillSelector` maps `IntentName` from `INTENT_CATALOG` via metadata priority + DAG topology without probabilistic graph loops. | State machines can require extra framework scaffolding to enforce strictly bounded single-pass plans. |
| **Security & Permission Enforcement** | Deny-by-default `ExecutionContext` (`ContextVar`) is checked deterministically in `SkillExecutor` *before* every step and again in `MCPToolAllowlist` *before* every MCP tool call. | Framework tool nodes risk delegating tool selection/arguments directly to model tool-calling loops if not heavily wrapped. |
| **Transparency & Auditability** | Every step emits typed `SkillExecutionRecord`, `StepInputBinding`, source attribution, and `GuardrailSummary` inside `ExecutionTrace` cleanly inspectable by React. | Extra adapter layers needed to project framework checkpoints into strict frontend Zod contracts. |
| **Operational Footprint** | Lean async Python (~500 lines across orchestrator, selector, validator, executor) with direct `asyncio.wait_for` cancellation control. | Additional graph state runtime, dependencies, and abstraction indirection. |

---

## 3. Core Backend Components

### 3.1 Frontend / Backend Interaction
- Browser code ([client.ts](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/api/client.ts), [agentApi.ts](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/api/agentApi.ts)) sends relative same-origin requests (`/health`, `/api/v1/agent/skills`, `/api/v1/agent/chat`, `/api/v1/reports/{artifact_id}/download`) when served behind Vite dev proxy or Caddy (or configured Cloudflare Pages API base URL).
- `AgentChatRequest` enforces `extra="forbid"`, accepting strictly `{ "query": string }` (1–4000 chars); `AgentChatResponse` validates deterministically against frontend Zod schemas (`apiSchemas.ts`), including `generated_artifacts` (`ReportArtifactMetadataSchema`) rendered by `ReportArtifactCard`.
- Browser cancellation via `AbortController` (`"Stop waiting"`) aborts client fetch waiting without falsely claiming backend cancellation.

### 3.2 Intent Detection & Deterministic Validation
- **Single-source catalog:** `INTENT_CATALOG` ([catalog.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/intent/catalog.py)) defines all 11 `IntentName` values (`get_employee_details`, `get_projects`, `get_tasks`, `get_customer_activity`, `search_documents`, `compare_projects_with_policy`, `get_department_info`, `generate_report`, `general_conversation`, `ambiguous`, `unsupported`), required `MissingParameterGroup`s, and optional filters (including `report_type`, `report_format`, `project_id`, `start_date`, `end_date`, `group_by`, `sort_by`).
- **Classification:** `IntentDetector` normalizes queries, prompts Gemini via `LLMService.generate_structured(..., response_schema=LLMIntentOutput, temperature=0.0)`, and delegates to `validate_intent_output()` ([validator.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/intent/validator.py)) to reject unresolved pronoun references (e.g., `"his tasks"`), detect missing required groups (including vague `generate_report` queries lacking both report type and filter targets), track `is_low_confidence`, and guarantee `unsupported` intents never execute skills.

### 3.3 Skill Registry, DAG Selection & Input Binding

```mermaid
flowchart TD
    PlanStart["IntentDetectionResult"] --> Selector["SkillSelector.select()"]
    Selector -->|"compare_projects_with_policy"| DBStep["Step 1: database (get_projects)"]
    Selector -->|"compare_projects_with_policy"| DocStep["Step 2: document (search_documents)"]
    DBStep -->|"InputBinding: projects -> projects"| BizStep["Step 3: business (compare_projects_with_policy)"]
    DocStep -->|"InputBinding: excerpts -> policy_excerpts"| BizStep
    Selector -->|"generate_report"| RepDB["Step 1: database (get_projects)"]
    Selector -->|"generate_report"| RepDoc["Step 2: document (search_documents)"]
    RepDB -->|"InputBinding: projects -> projects"| RepStep["Step 3: report_generation (generate_report)"]
    RepDoc -->|"InputBinding: excerpts -> policy_excerpts"| RepStep
    BizStep --> Final["ExecutionBundle + ExecutionTrace"]
    RepStep --> ArtifactStore["SecureArtifactStore -> generated_artifacts"]
```

- **Skill Registry ([registry.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/skills/registry.py)):** Registers 6 built-in skills (`database`, `document`, `api`, `business`, `report_generation`, `email_assistant`), validates `BaseSkill` contracts, input/output schema field compatibility (`_validate_binding_compatibility`), and dependency acyclicity at startup via `validate_all()`. Captures an immutable `SkillRegistrySnapshot` wrapped in `ReadOnlySkillView` per request.
- **Skill Selection ([selector.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/agent/selector.py)):** Discovers enabled skills sorted by `(priority, name)`. Both `BusinessSkill` (`priority=50`) and `ReportGenerationSkill` (`priority=40`, `required_permissions=("reports:generate",)`) declare `depends_on_skills=("database", "document")` and declarative `InputBinding` mappings rather than hardcoding agent logic.
- **Skill Execution ([executor.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/agent/executor.py)):** Validates plan topology (`validate_and_order_execution_plan`), checks `skill.required_permissions <= context.granted_permissions`, binds task-local `ExecutionContext` via `ContextVar` around `skill.execute()`, skips steps whose upstream dependencies failed/denied/blocked, and records latency and status (`success`, `failed`, `denied`, `skipped`, `blocked`).
- **Deterministic Multi-Format Report Engine ([backend/app/reports/](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/)):** `ReportGenerationSkill` reads normalized, PII-screened synthetic workplace records via `build_report_bundle()` ([builder.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/builder.py)), renders any of 7 formats (`pdf`, `xlsx`, `docx`, `pptx`, `csv`, `json`, `md`) via [formatters.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/formatters.py), validates file bytes, and persists artifacts under opaque `rep_*` IDs + SHA-256 digests in `SecureArtifactStore` ([storage.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/storage.py)). See [`docs/report-generation.md`](report-generation.md).

### 3.4 MCP Client & Server Architecture

```mermaid
flowchart LR
    Exec["SkillExecutor"] --> Providers["MCPDataProviders (mcp.py)"]
    Providers --> Manager["MCPClientManager"]
    Manager --> Allowlist["MCPToolAllowlist (read-only, exact pairs)"]
    Allowlist --> ActorDB["_MCPServerActor (database_server, q<=32)"]
    Allowlist --> ActorDoc["_MCPServerActor (document_server, q<=32)"]
    Allowlist -.-> ActorAPI["_MCPServerActor (api_server, optional)"]
    ActorDB <-->|"AnyIO stdio JSON-RPC"| ProcDB["python -m app.mcp.servers.database_server"]
    ActorDoc <-->|"AnyIO stdio JSON-RPC"| ProcDoc["python -m app.mcp.servers.document_server"]
    ActorAPI <-.->|"AnyIO stdio JSON-RPC"| ProcAPI["python -m app.mcp.servers.api_server"]
```

- **Dedicated Actor Tasks ([client.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/client.py)):** Each MCP server runs inside its own `_MCPServerActor` task so AnyIO `Client` cancel scopes are always entered and exited by the exact owning task. Each actor maintains `_queue = asyncio.Queue(maxsize=max_pending_calls + 8)` so `_StopCommand`, `_ReconnectCommand`, and `_CheckPoolCommand` retain control headroom under call saturation.
- **Servers ([runtime.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/runtime.py)):**
  - `database_server`: Connects to Neon `-pooler` via `psycopg_pool.ConnectionPool` (`min_size=1`, `max_size=5` default / `3` demo) using `MCP_DATABASE_URL` (`intent_readonly`). Every call executes inside `SET TRANSACTION READ ONLY` and transaction-local `statement_timeout`.
  - `document_server`: Serves `.pdf`, `.docx`, `.md`, `.txt`, and `.json` files strictly inside non-symlink `MCP_DOCS_ROOT_DIR`, combined with Neon `pgvector` cosine similarity + PostgreSQL full-text search via `ReadOnlyDocumentVectorRepository`.
  - `api_server`: Optional CRM REST server (`MCP_API_ENABLED`, `false` by default in local Compose) guarded by `SSRFSafeAsyncTransport`. When `MCP_API_ENABLED=false`, `build_default_skill_registry()` cleanly marks `APISkill` disabled.

### 3.5 GuardrailsService, Gemini Integration & Fallbacks
- **Shared Production Identity:** FastAPI `lifespan` constructs a single `GuardrailsService` and passes that identical object (`is` check) to `SkillExecutor`, `SkillBasedAgent`, and `/api/v1/intent/detect`.
- **Gemini (`google-genai==1.75.0`):** `GeminiProvider` explicitly sets `vertexai=False`. `LLMService` bounds active calls (`max_concurrent_llm_requests=12`), retries transient `429`/`5xx`/timeouts with exponential backoff + full jitter (without holding the semaphore during sleep), and enforces `count_tokens <= 2000` before embedding batches.
- **Deterministic Synthesis Fallback:** If Gemini synthesis fails, times out, or produces an ungrounded/blocked answer, `SkillBasedAgent` switches cleanly to `_build_deterministic_fallback_answer()`, passes it through `OutputGrounder`, and sets `used_synthesis_fallback=True`.

### 3.6 Concurrency, Deadlines & Backpressure
- Route semaphores initialized in `lifespan`: `max_concurrent_agent_requests=8` (`120.0s` deadline) and `max_concurrent_intent_requests=16` (`45.0s` deadline), with `0.25s` fast-fail acquisition returning `HTTP 503` + `Retry-After: 2`.
- MCP backpressure rejects overflow beyond `mcp_max_pending_calls_per_server=32` with `MCPBackpressureError` (propagated as `HTTP 503` without corrupting actor health).
- Cancellation cleans up `call_task` / `probe_task` inside the owning actor before closing the session, and resets `ExecutionContext`, `request_id`, and semaphores in `finally`. Note: `asyncio.wait_for` awaits cancellation cleanup before returning `TimeoutError`, so wall-clock time under cleanup can slightly exceed the nominal route deadline.
