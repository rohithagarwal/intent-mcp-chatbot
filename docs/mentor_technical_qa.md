# Mentor & Leadership Technical Q&A

Prepared engineering responses covering design choices, security boundaries, failure modes, and production tradeoffs observed in the codebase.

---

## 1. Architecture & Orchestration

### Q1: Why build a Custom Skill-Based Agent instead of using LangGraph or an autonomous ReAct agent?
**Answer:** Enterprise internal support queries have strict audit, permission, and determinism requirements. With an unconstrained ReAct loop, the LLM decides at runtime which tools to call and how many hops to take. Here, Gemini is scoped strictly to two bounded tasks: structured classification (`IntentDetector`) and grounded summarization (`SkillBasedAgent` synthesis). In between, Python code owns `IntentValidator`, `SkillSelector`, topological DAG ordering, `InputBinding`, and fail-closed permission checks—guaranteeing finite execution, predictable latency bounds (`120s` max), and reproducible `ExecutionTrace` audits.

### Q2: How does the Intent Detection engine avoid prompt-injection or unauthorized action escalation?
**Answer:** First, `GuardrailsService.screen_input` screens and normalizes the query before Gemini sees it. Second, `detect_intent` runs with a zero-permission `ExecutionContext` (`frozenset()` in `get_intent_execution_context`) and temperature `0.0` against strict `LLMIntentOutput` JSON schema validation (`extra="forbid"`). Third, `IntentValidator` deterministically overrides low confidence (`< 0.55`), ambiguous intents, or missing required parameter groups—meaning intent output can only recommend a `clarification_required`, `unsupported`, or candidate `IntentName`, never authorize tool execution.

### Q3: How does multi-skill composition work when a question needs both database rows and policy documents?
**Answer:** Each `SkillOperationSpec` declares `depends_on_skills` and explicit `InputBinding` rules (mapping `(source_skill, source_operation, source_output_field)` to `target_input_field`). For `compare_projects_with_policy`, `SkillSelector` resolves the dependency chain (`database` -> `document` -> `business`), validates the topological DAG has no cycles, executes steps in order in `SkillExecutor`, binds upstream structured outputs into `BusinessSkill`, and synthesizes one answer with deduplicated citations.

---

## 2. Model Context Protocol (MCP) Design

### Q4: Why spawn MCP servers as separate stdio subprocesses instead of importing DB/document code directly?
**Answer:** Stdio subprocess separation enforces process, credential, and failure isolation using the official `mcp` SDK:
- `database_server` receives only `MCP_DATABASE_URL` (`intent_readonly`) and DB pool limits.
- `document_server` receives sandboxed `MCP_DOCS_ROOT_DIR` plus read-only DB/embedding config when vector search is active.
- `api_server` (when enabled) receives only approved HTTPS host config and optional API bearer token.
- Each process starts via `get_default_environment()` + explicit `MCPServerConfig.env` allowlisting, writes diagnostics solely to `stderr` so `stdout` JSON-RPC framing stays intact, and cannot elevate backend API memory into another server's credentials.

### Q5: How do you prevent blocking the FastAPI event loop or corrupting stdio transport under concurrent load?
**Answer:** `MCPClientManager` isolates each server inside a dedicated `_MCPServerActor` task managing an `asyncio.Queue` (max `32` pending calls via `MCP_MAX_PENDING_CALLS_PER_SERVER`). Concurrent HTTP requests submit `_CallCommand` futures rather than racing directly over a shared pipe. Saturated queues fail fast with `MCPBackpressureError` (`HTTP 503` + `Retry-After: 2`), and cancelling an HTTP request cancels its awaiting future cleanly without leaving orphaned pipe reads.

### Q6: How do you guarantee MCP remains strictly read-only?
**Answer:** Defense across four layers:
1. PostgreSQL role `intent_readonly` has `SELECT`-only privileges; admin DSN (`NEON_ADMIN_DATABASE_URL`) is blocked from runtime config and rejected by `database_server` / `document_server`.
2. Every DB pool connection configures read-only session settings and `MCP_DB_STATEMENT_TIMEOUT_MS=5000`.
3. `MCPClientManager` initializes with `allow_writes=False` and filters calls through `build_default_mcp_allowlist()` (strictly 7 read tools).
4. `internal://readiness/pool` is exposed only via a private resource handler used exclusively by `/health/ready`, never as an LLM tool.

---

## 3. Retrieval, Grounding & Guardrails

### Q7: How does document search avoid hallucinating policy text or leaking prompt-injection instructions inside files?
**Answer:**
1. Ingestion and retrieval validate `MCP_DOCS_ROOT_DIR` against traversal, symlinks, and reparse points, capping file bytes (`262,144`) and excerpts (`10`).
2. `document_server` blends `pgvector` cosine similarity (`gemini-embedding-001`, `1536` dimensions, weight `0.70`) with PostgreSQL full-text search (weight `0.30`).
3. `GuardrailsService` strips untrusted instruction patterns inside retrieved chunks (`guardrails_retrieval_sanitization_enabled=true`), enforces a `24,000`-character retrieved budget, wraps context cleanly inside untrusted data delimiters, and verifies key identifiers via post-synthesis grounding (`guardrails.py`).
4. If Gemini synthesis fails or times out, deterministic fallback synthesis (`used_synthesis_fallback=true`) returns formatted retrieved facts without fabrication.

### Q8: Where are secrets and PII redacted?
**Answer:** Redaction operates in three places: recursive log sanitization (`set_log_redactors` on stdout logs plus `_sanitize_error_detail` on MCP errors), output `GuardrailsService` screening (`pii.py` + secret pattern scanning before returning API JSON), and image/bundle isolation (no `.env*` baked into Docker images and empty `VITE_API_BASE_URL`).

---

## 4. Production Hardening, Reliability & Frontend Security

### Q9: What stops slow clients, huge payloads, or bursty traffic from exhausting memory or Neon connections?
**Answer:**
- **Payload cap:** Caddy (`32KB`) and FastAPI `StreamingBodyLimitMiddleware` (`MAX_REQUEST_BODY_BYTES=32768`) abort oversized request streams cleanly with `HTTP 413`.
- **Bounded concurrency & deadlines:** Agent (`8` concurrent, `120s` timeout), Intent (`16` concurrent, `45s` timeout), LLM (`12` concurrent, released between backoff retries), and MCP (`32` queued per server).
- **Neon connection bounding:** Single Uvicorn worker (`--workers 1`) x `2` DB-connected MCP processes (`database_server` + `document_server`) x `MCP_DB_POOL_MAX_SIZE=3` keeps maximum demo Neon connections strictly `<= 6` (or `<= 10` at default `5`).

### Q10: Why trust `X-Forwarded-Proto` only from `TRUSTED_PROXY_IPS` and skip HSTS on localhost?
**Answer:** Accepting arbitrary `X-Forwarded-Proto: https` headers lets external attackers spoof HTTPS state and bypass TLS checks. `_is_trusted_https_request` checks `HTTPS_ENFORCED`, transport scheme, or verified `client_ip in TRUSTED_PROXY_IPS` (`172.28.0.0/24` for Compose Caddy). HSTS is emitted strictly when `APP_ENV == "production"` over trusted HTTPS—omitted on local `localhost` Compose so HTTP Vite development (`http://localhost:5173`) is not locked by browser HSTS caches, and `HSTS_INCLUDE_SUBDOMAINS` remains `false` by default until explicitly verified across subdomains.

### Q11: How does the React frontend protect users and handle permissions safely?
**Answer:**
- React renders markdown/text cleanly without `dangerouslySetInnerHTML` (verified against `<script>`, `<img>`, and `<svg>` XSS vectors in `SecurityAndXss.test.tsx`).
- Strict CSP (`default-src 'self'`, `object-src 'none'`, `frame-ancestors 'none'`) is enforced by Caddy on HTML assets, and `no-store` API caching prevents stale sensitive payloads.
- `GET /api/v1/agent/skills` metadata is projected via `toPublicSkillSummary` in `chat.ts` so internal permission identifiers and schemas are never rendered in the sidebar, and `POST /api/v1/agent/chat` strictly sends `{"query"}` while permissions stay server-side in `ExecutionContext`.

---

## 5. Graceful Shutdown & Future Scaling

### Q12: What happens if a container stops (`SIGTERM`) while a multi-skill request is still running?
**Answer:** Verified live in Stage 9C: Uvicorn runs as PID 1 (`--workers 1 --timeout-graceful-shutdown 30` with Compose `stop_grace_period: 45s`), stops accepting new requests on `SIGTERM`, allows the in-flight multi-skill request to finish (`200 completed` verified in `12.41s`), then closes `MCPClientManager` subprocesses and `LLMService` `httpx` clients cleanly inside FastAPI `lifespan` (`exit code 0`).

### Q13: What changes are needed to move from local mentor demo to production enterprise rollout?
**Answer:** Five explicit upgrades tracked in [known_limitations.md](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/docs/known_limitations.md): (1) register an OIDC/SSO `ExecutionContextResolver` on `app.state.execution_context_resolver`; (2) replace synthetic data/policies with approved enterprise records & enable CRM API MCP credentials (`MCP_API_ENABLED=true`); (3) deploy behind public DNS with ACME TLS and `APP_ENV=production`; (4) introduce external distributed rate limiting + shared read-only corpus storage if scaling beyond 1 worker; and (5) wire CI/CD test gates and centralized log aggregation.
