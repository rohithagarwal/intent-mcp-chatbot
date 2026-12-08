# 01 — System Architecture

> **Goal:** Understand every layer of the system, how components communicate, and where security/trust boundaries sit.

---

## 1. Full System Architecture Diagram

```mermaid
flowchart TB
    User["User Browser (React 18 + Zod + Turnstile Widget)"]

    subgraph Edge["Edge / Proxy Layer"]
        ViteProxy["Local Dev Proxy (Vite :5173 -> :8000)"]
        Caddy["Local Docker Caddy (:8443 tls internal)"]
        CFPages["Public Cloudflare Pages (_headers CSP + Turnstile)"]
    end

    subgraph Backend["FastAPI Backend Process (Uvicorn --workers 1)"]
        MW["ASGI Middleware Stack (RequestID, Streaming 32KiB Cap, CORS, Error Sanitizer)"]
        Abuse["Public Abuse Gate (TurnstileVerifier, Per-IP & GlobalQuotaLimiter)"]
        CtxDep["Server ExecutionContext Resolver (Deny-by-Default Permissions)"]

        subgraph CoreServices["Orchestration & AI Services"]
            GS["GuardrailsService (Input, Retrieval, Embedding, Output, Logs)"]
            IntentSvc["IntentService -> IntentDetector + IntentValidator"]
            Agent["SkillBasedAgent (Custom Single-Pass Orchestrator)"]
            Selector["SkillSelector + PlanValidator (DAG Topological Sort)"]
            Exec["SkillExecutor (ContextVar + InputBinding + Step Trace)"]
            LLM["LLMService (Retry/Jitter, Semaphore, Rolling RPM Limiters)"]
            Gemini["GeminiProvider (google-genai SDK, vertexai=False)"]
        end

        subgraph SkillLayer["SkillRegistry & Providers"]
            Skills["Skills (Database, Document, API, Business)"]
            Providers["MCP Data Providers (protocols.py / mcp.py / synthetic.py)"]
            MCPMgr["MCPClientManager + MCPToolAllowlist (allow_writes=False)"]
        end
    end

    subgraph MCPSubprocesses["Isolated MCP Child Subprocesses (Stdio JSON-RPC)"]
        DBProc["database_server (_MCPServerActor queue<=32)"]
        DocProc["document_server (_MCPServerActor queue<=32)"]
        APIProc["api_server (Optional SSRFSafeAsyncTransport)"]
    end

    subgraph External["External Services & Storage"]
        GeminiAPI["Google Gemini API (gemini-3.5-flash-lite & gemini-embedding-001)"]
        Neon["Neon PostgreSQL + pgvector (intent_readonly, -pooler TLS)"]
        DocsFS["Read-Only Corpus Dir (backend/data/documents :ro)"]
        CRM["External CRM HTTPS Host (Disabled by Default)"]
    end

    User --> ViteProxy
    User --> Caddy
    User --> CFPages
    ViteProxy --> MW
    Caddy --> MW
    CFPages -->|"HTTPS POST /api/v1/agent/chat"| MW
    MW --> Abuse --> CtxDep --> Agent
    Agent <--> GS
    Agent --> IntentSvc --> LLM --> Gemini --> GeminiAPI
    Agent --> Selector --> Exec --> Skills --> Providers --> MCPMgr
    MCPMgr <-->|"JSON-RPC stdio"| DBProc
    MCPMgr <-->|"JSON-RPC stdio"| DocProc
    MCPMgr <-.->|"JSON-RPC stdio (when MCP_API_ENABLED=true)"| APIProc
    DBProc -->|"SELECT + SET TRANSACTION READ ONLY"| Neon
    DocProc -->|"Vector HNSW + FTS SELECT"| Neon
    DocProc -->|"Query Embedding"| GeminiAPI
    DocProc -->|"O_NOFOLLOW / lstat verified"| DocsFS
    APIProc -.->|"DNS-pinned HTTPS GET (no redirects)"| CRM
```

---

## 2. Architectural Layer Breakdown

### Layer 1: Presentation & Client Contracts (`frontend/src/`)
- **Single-Page App:** React manages an ephemeral in-browser chat timeline (`chatReducer` in [`state/chatContext.tsx`](../../frontend/src/state/chatContext.tsx)). Reloading clears the transcript; the backend stores nothing.
- **Strict Contracts:** Request and response shapes are validated at runtime with Zod `z.strictObject(...)` ([`schemas/apiSchemas.ts`](../../frontend/src/schemas/apiSchemas.ts)).
- **UI Safety:** Renders plain text nodes (no `dangerouslySetInnerHTML`), projects `SkillMetadata` through `toPublicSkillSummary()` so internal permissions stay hidden, and handles cold-start Render wakeups with bounded retries.

### Layer 2: Edge, Proxy & FastAPI Middleware (`deploy/` + `backend/app/middleware.py`)
- **Body Size Defense:** Caddy caps at `32KB`, and FastAPI's `StreamingBodyLimitMiddleware` counts streamed chunks (`<= 32,768` bytes, rejecting `HTTP 413`).
- **Context & Security Headers:** `RequestContextAndSecurityMiddleware` binds a validated `X-Request-ID`, injects `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Content-Security-Policy`, `Cache-Control: no-store` on `/api/*`, and HSTS only in `production` over confirmed HTTPS.
- **Abuse Gate (`api/abuse_protection.py`):** Preflights Cloudflare Turnstile token -> checks per-IP token bucket -> verifies Turnstile with Cloudflare Siteverify -> checks `GlobalQuotaLimiter` (`3` RPM rolling, `100`/UTC-day process cap in Render prod).

### Layer 3: AI & Orchestration Core (`intent/`, `agent/`, `llm/`, `services/`)
- **`LLMService` + `GeminiProvider`:** Wraps `google-genai`. Enforces timeouts, retry with exponential backoff + full jitter, concurrency semaphores, and rolling RPM limiters.
- **`IntentDetector` + `validate_intent_output`:** Classifies the sanitized query into 10 canonical intents and 12 entity fields (`temperature=0.0`, JSON schema `LLMIntentOutput`), then applies deterministic rules (unresolved pronoun detection, missing required parameter groups, confidence threshold tracking).
- **`SkillBasedAgent` + `SkillSelector` + `SkillExecutor`:** Builds a verified DAG of skills for the validated intent, checks server-side `ExecutionContext` permissions per step, resolves `StepInputBinding` data flow, and runs grounded answer synthesis (with deterministic fallback if Gemini fails).

### Layer 4: Skills & Isolated MCP Subprocesses (`skills/`, `mcp/`)
- **Skills (`DatabaseSkill`, `DocumentSkill`, `APISkill`, `BusinessSkill`):** Declare intents, permissions, schemas, dependencies, and input bindings (`BaseSkill`). They talk to abstract protocols (`DatabaseDataProvider`, `DocumentDataProvider`, `APIDataProvider`), not directly to SQL or HTTP.
- **MCP Client (`MCPClientManager` + `_MCPServerActor`):** Owns one asyncio actor task per subprocess (`queue maxsize = mcp_max_pending_calls_per_server + 8`) so AnyIO cancel scopes stay affine to one task. Enforces `MCPToolAllowlist` (`allow_writes=False`, 7 read-only tools) and `jsonschema` input validation before transport.
- **MCP Servers (`mcp/servers/`):** Child processes spawned via `sys.executable -m app.mcp.servers.<name>` with clean allowlisted environments (`get_default_environment()` + `MCPServerConfig.env`). Diagnostics go to `stderr`; `stdout` is strictly JSON-RPC.

### Layer 5: Guardrails & Retrieval (`guardrails/`, `retrieval/`, `db/`)
- **`GuardrailsService`:** Shared singleton enforced across 4 checkpoints (pre-intent `screen_input`, per-step `inspect_step_result`, pre-synthesis `inspect_retrieved_bundle`, post-synthesis `validate_output` / `OutputGrounder`, plus `sanitize_embedding_inputs` and recursive log redaction).
- **Hybrid RAG & Neon (`retrieval/`, `db/`):** Offline admin scripts (`provision_neon_db.py`, `ingest_documents.py`) use `NEON_ADMIN_DATABASE_URL` to populate PostgreSQL + `pgvector` (`vector(1536)` + HNSW + GIN FTS). Runtime MCP processes strictly use `MCP_DATABASE_URL` (`intent_readonly` role, `-pooler` TLS, `SET TRANSACTION READ ONLY`).

---

## 3. Core Architecture Distinctions (Read Before Diving Deeper)

Many beginners conflate adjacent concepts in AI systems. Keep these **9 boundaries** crystal clear as you read the code:

1. **What the LLM Does vs. What Deterministic Code Does:** Gemini only classifies intent (`LLMIntentOutput`), embeds queries (`1536`-dim vector), and drafts grounded prose. Python decides *which* skills run, *in what order*, *whether permissions allow it*, *which MCP tools can execute*, and *whether citations/IDs in the final answer are real*.
2. **Intent Detection vs. Skill Selection:** Intent detection (`IntentDetector`) turns messy human text into structured semantics (`intent="compare_projects_with_policy"`, `employee_name="Rohit Sharma"`). Skill selection (`SkillSelector`) is a pure table/priority lookup over an immutable `SkillRegistrySnapshot` — zero LLM calls involved.
3. **Skill Selection vs. Skill Execution:** `SkillSelector` outputs an immutable plan (`ExecutionPlan`). `SkillExecutor` actually runs it: validating the DAG, rejecting missing permissions (`denied`), skipping children of failed steps (`skipped`), binding upstream outputs (`StepInputBinding`), binding `ContextVar`, and enforcing retrieval guardrails.
4. **Agent Orchestration vs. MCP Communication:** `SkillBasedAgent` and `SkillExecutor` think in high-level business capabilities (`DatabaseSkill.execute`). `MCPDataProviders` and `MCPClientManager` translate those calls into low-level stdio JSON-RPC `call_tool("database_server", "db_get_projects", args)` over isolated OS pipes.
5. **Tools vs. MCP Servers:** An **MCP server** (`database_server`) is an isolated OS child process holding credentials/pools. A **tool** (`db_get_projects`) is one specific JSON-Schema operation exposed by that server and gated by `MCPToolAllowlist`.
6. **Database Retrieval vs. Document Retrieval:** Database retrieval queries normalized relational tables (`departments`, `employees`, `projects`, `tasks`) with exact parameterized `SELECT` filters. Document retrieval searches unstructured text chunks (`documents`, `document_chunks` + `:ro` disk fallback) returning ranked excerpts + `CHK-*` citations.
7. **Lexical Search vs. Semantic Search:** Lexical search matches exact keywords/tokens via PostgreSQL `to_tsvector('simple', ...)` + `plainto_tsquery` + `ILIKE` (`weight 0.30`). Semantic search matches meaning via `gemini-embedding-001` cosine distance `embedding <=> %s::vector` on `pgvector` HNSW (`weight 0.70`).
8. **Guardrails vs. Validation:** Validation ensures **structural & domain correctness** (Pydantic types, `1..4000` char queries, DAG acyclicity, `jsonschema` tool inputs). Guardrails ensure **safety, privacy, and truthfulness** (prompt-injection blocking, secret fingerprinting, PII redaction, `<untrusted_retrieved_data>` sandboxing, citation grounding).
9. **Direct LLM Generation vs. Grounded Synthesis:** `general_conversation` asks Gemini to reply conversationally without retrieved tools (`require_grounded=False`). Knowledge queries wrap sanitized MCP JSON inside `<untrusted_retrieved_data>` delimiters, then `OutputGrounder` (`require_grounded=True`) audits every `EMP-*`/`PRJ-*`/`TSK-*`/`CHK-*`/filename reference and falls back to deterministic Python formatting on mismatch.

---

## 4. Trust Boundaries Summary

| Boundary | Enforcement Mechanism | Code Reference |
|---|---|---|
| Browser -> Backend | Strict `{ query }` JSON schema (`extra="forbid"`), Turnstile token, 32 KiB limit | [`backend/app/models/agent.py`](../../backend/app/models/agent.py), [`backend/app/middleware.py`](../../backend/app/middleware.py) |
| Backend Route -> Agent | Server-side `ExecutionContext` (`resolve_agent_permissions`), concurrency semaphores | [`backend/app/api/dependencies.py`](../../backend/app/api/dependencies.py) |
| Untrusted User Text -> LLM | `GuardrailsService.screen_input`, `<user_query>` XML wrapper, `temp=0.0` | [`backend/app/guardrails/service.py`](../../backend/app/guardrails/service.py), [`backend/app/intent/prompts.py`](../../backend/app/intent/prompts.py) |
| Agent -> MCP Subprocess | `MCPToolAllowlist` (`allow_writes=False`), `jsonschema`, isolated `env` dict | [`backend/app/mcp/policy.py`](../../backend/app/mcp/policy.py), [`backend/app/mcp/client.py`](../../backend/app/mcp/client.py) |
| MCP Server -> External Resource | `intent_readonly` + `SET TRANSACTION READ ONLY`, `O_NOFOLLOW`/`lstat` sandbox, SSRF DNS pinning | [`backend/app/mcp/servers/`](../../backend/app/mcp/servers) |
| Retrieved Data -> Synthesis LLM | Per-step + bundle `RetrievalSanitizer`, `24,000` char cap, `<untrusted_retrieved_data>` | [`backend/app/guardrails/grounding.py`](../../backend/app/guardrails/grounding.py) |
| LLM Answer -> Browser | `OutputGrounder` ID/citation checks, PII/secret scrubbing, deterministic fallback | [`backend/app/guardrails/grounding.py`](../../backend/app/guardrails/grounding.py), [`backend/app/agent/orchestrator.py`](../../backend/app/agent/orchestrator.py) |

**Next:** [02 — Complete Request Lifecycle](02-complete-request-lifecycle.md)
