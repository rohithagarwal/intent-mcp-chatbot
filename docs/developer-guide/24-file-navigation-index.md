# 24 — File Navigation Index, Repository Audit & 14-Lesson Curriculum

> **Goal:** One master hub containing (1) **where every file lives**, (2) the **complete Phase 1 Repository Audit Inventory** (including deleted placeholders), and (3) a structured **14-Lesson Guided Code-Reading Curriculum**.

---

## 1. Quick Layer-to-Source Navigation

| Architectural Concern | Primary Files / Directories |
|---|---|
| **Backend Boot, Middleware & Config** | `backend/app/main.py`, `backend/app/middleware.py`, `backend/app/config.py`, `backend/app/utils/logging.py` |
| **HTTP Routes, Dependencies & Turnstile/Rate Limits** | `backend/app/api/{agent.py, intent.py, health.py, llm.py, dependencies.py, abuse_protection.py}`, `backend/app/models/*` |
| **Gemini & Resilience Service** | `backend/app/llm/{base.py, factory.py, exceptions.py, schemas.py, providers/gemini.py}`, `backend/app/services/llm_service.py` |
| **Intent Catalog & Validation** | `backend/app/intent/{catalog.py, prompts.py, detector.py, validator.py, schemas.py}`, `backend/app/services/intent_service.py` |
| **Custom Skill Agent** | `backend/app/agent/{orchestrator.py, selector.py, plan_validator.py, executor.py, schemas.py}` |
| **Skills & Data Providers** | `backend/app/skills/{base.py, context.py, registry.py, schemas.py, database_skill.py, document_skill.py, api_skill.py, business_skill.py}`, `backend/app/skills/providers/{protocols.py, mcp.py, synthetic.py}` |
| **MCP Client, Allowlist & Servers** | `backend/app/mcp/{client.py, policy.py, runtime.py, schemas.py, exceptions.py}`, `backend/app/mcp/servers/{database_server.py, document_server.py, api_server.py}` |
| **RAG Ingestion, Embeddings & pgvector** | `backend/app/retrieval/{extractors.py, normalizer.py, chunker.py, query_embedder.py, vector_store.py, ingestion.py, schemas.py}`, `backend/scripts/{provision_neon_db.py, ingest_documents.py}`, `backend/db/*.sql`, `backend/data/documents/*.md` |
| **Guardrails & Grounding** | `backend/app/guardrails/{service.py, patterns.py, pii.py, secrets.py, grounding.py, schemas.py, exceptions.py}` |
| **Frontend React SPA & Contracts** | `frontend/src/{App.tsx, main.tsx}`, `frontend/src/api/*`, `frontend/src/state/chatContext.tsx`, `frontend/src/schemas/apiSchemas.ts`, `frontend/src/utils/*`, `frontend/src/components/*`, `frontend/src/styles/*` |
| **Containers, Proxy & Env Templates** | `backend/Dockerfile`, `frontend/Dockerfile`, `deploy/compose.yml`, `deploy/caddy/Caddyfile`, `deploy/nginx/default.conf`, `backend/.env*.example`, `frontend/.env.example`, `frontend/vite.config.ts` |

---

## 2. Phase 1 & Phase 2 Repository Audit Inventory

### Safely Removed Unused Placeholder Files (6 files, `0` code/test/Docker references)
During repository cleanup, six empty (`0`-byte) scaffolding files created during initial repo setup—with **zero** Python/TypeScript imports, zero `Dockerfile` references, and zero test references—were cleanly removed via `git rm` (along with their empty parent folders):
1. `backend/app/database/__init__.py` (`0` bytes; database runtime logic lives in `mcp/servers/database_server.py` and `retrieval/vector_store.py`)
2. `frontend/.gitkeep` (`0` bytes; `frontend/` contains active source/build files)
3. `mcp_servers/api_server/.gitkeep` (`0` bytes; real server lives at `backend/app/mcp/servers/api_server.py`)
4. `mcp_servers/database_server/.gitkeep` (`0` bytes; real server lives at `backend/app/mcp/servers/database_server.py`)
5. `mcp_servers/document_server/.gitkeep` (`0` bytes; real server lives at `backend/app/mcp/servers/document_server.py`)
6. `sample_data/.gitkeep` (`0` bytes; real synthetic corpus lives in `backend/data/documents/`)

*(Note: `.dockerignore` harmlessly retains `sample_data/` exclusion; `neon.ts` and root `package.json` were intentionally kept to preserve the workspace `@neon/config` CLI binding.)*

### Complete Tracked File Audit Table

| File / Path | Responsibility | Important Functions / Classes | Used By | Keep / Remove |
|---|---|---|---|---|
| `README.md` | Top-level navigation hub & quickstart | Overview, stack, doc links, setup | Developers / GitHub | Keep |
| `neon.ts`, `package.json`, `package-lock.json` | Root Neon CLI env helper | `@neon/config`, `neon()` client | Local Neon CLI tooling | Keep |
| `backend/Dockerfile`, `frontend/Dockerfile` | Multi-stage non-root container builds | Builder/runtime stages (`appuser`, `nginx`) | Docker Compose & Render | Keep |
| `deploy/compose.yml`, `deploy/caddy/Caddyfile`, `deploy/nginx/default.conf` | Local 3-container TLS stack | Internal bridge `172.28.0.0/24`, SPA + API proxy | Local demo (`:8443`) | Keep |
| `backend/app/config.py` | Typed env config & prod invariants | `Settings`, `get_settings` | All backend modules | Keep |
| `backend/app/main.py` | FastAPI factory, lifespan, middleware, routers | `create_app`, `lifespan`, `build_default_skill_registry` | Uvicorn runtime & tests | Keep |
| `backend/app/middleware.py` | Pure ASGI security, body cap & error middlewares | `RequestContextAndSecurityMiddleware`, `StreamingBodyLimitMiddleware`, `UnhandledExceptionSanitizerMiddleware`, `apply_security_headers` | `main.py` | Keep |
| `backend/app/utils/logging.py` | JSON logs & recursive credential/PII scrubbing | `StructuredJsonFormatter`, `redact_sensitive`, `set_log_redactors`, `configure_mcp_subprocess_logging` | App + MCP subprocesses | Keep |
| `backend/app/api/abuse_protection.py` | Turnstile, per-IP & global quota gating | `TurnstileVerifier`, `InMemoryRateLimiter`, `GlobalQuotaLimiter`, `enforce_public_abuse_protection` | `api/agent.py`, `api/intent.py` | Keep |
| `backend/app/api/dependencies.py` | Server `ExecutionContext`, semaphores, LLM HTTP error map | `get_request_execution_context`, `acquire_route_concurrency_permit`, `map_llm_error_to_http` | All API routes | Keep |
| `backend/app/api/{health.py, agent.py, intent.py, llm.py}` | HTTP endpoints | `health_check`, `readiness_check`, `agent_chat_endpoint`, `detect_intent_endpoint`, `test_llm_prompt` | FastAPI routers | Keep |
| `backend/app/models/{health.py, agent.py, intent.py, llm.py}` | Strict API request/response schemas | `AgentChatRequest`, `AgentChatResponse`, `ReadinessResponse`, `IntentDetectResponse` | API routers | Keep |
| `backend/app/llm/{base.py, exceptions.py, factory.py, schemas.py, providers/gemini.py}` | Provider abstraction & Google Gemini SDK wrapper | `BaseLLMProvider`, `GeminiProvider`, `create_llm_provider`, `LLMError` hierarchy | `services/llm_service.py` | Keep |
| `backend/app/services/{llm_service.py, intent_service.py}` | LLM retry/RPM/concurrency & intent orchestration wrapper | `LLMService`, `_RollingOperationLimiter`, `IntentService` | `main.py`, agent, intent, retrieval | Keep |
| `backend/app/intent/{catalog.py, prompts.py, detector.py, validator.py, schemas.py}` | Single-source 10-intent classifier & validator | `INTENT_CATALOG`, `IntentDetector`, `validate_intent_output`, `LLMIntentOutput`, `IntentDetectionResult` | `IntentService`, skills | Keep |
| `backend/app/agent/{orchestrator.py, selector.py, plan_validator.py, executor.py, schemas.py}` | Custom single-pass DAG agent & synthesis fallback | `SkillBasedAgent`, `SkillSelector`, `validate_and_order_execution_plan`, `SkillExecutor`, `ExecutionPlan`, `AgentResult` | `api/agent.py`, `main.py` | Keep |
| `backend/app/skills/{base.py, context.py, registry.py, schemas.py}` | Skill abstractions, ContextVar, startup DAG validator | `BaseSkill`, `SkillRegistry`, `SkillRegistrySnapshot`, `ExecutionContext` | `main.py`, `agent/*`, concrete skills | Keep |
| `backend/app/skills/{database_skill.py, document_skill.py, api_skill.py, business_skill.py}` | Domain capability implementations | `DatabaseSkill`, `DocumentSkill`, `APISkill`, `BusinessSkill` | `build_default_skill_registry` | Keep |
| `backend/app/skills/providers/{protocols.py, mcp.py, synthetic.py}` | Provider protocols + MCP/synthetic backends | `MCPDatabaseDataProvider`, `MCPDocumentDataProvider`, `Synthetic*DataProvider` | `skills/*`, `main.py` | Keep |
| `backend/app/mcp/{client.py, policy.py, runtime.py, schemas.py, exceptions.py}` | Actor stdio MCP manager & fail-closed allowlist | `MCPClientManager`, `_MCPServerActor`, `MCPToolAllowlist`, `build_mcp_server_configs` | `main.py`, `providers/mcp.py` | Keep |
| `backend/app/mcp/servers/{database_server.py, document_server.py, api_server.py}` | Isolated stdio child MCP server processes | `DatabaseQueryExecutor`, `DocumentRepositoryExecutor`, `SSRFSafeAsyncTransport`, `APIClientExecutor` | Spawned by `MCPClientManager` | Keep |
| `backend/app/retrieval/{schemas.py, normalizer.py, extractors.py, chunker.py, query_embedder.py, vector_store.py, ingestion.py}` | Document extraction, chunking, RAG store & embedder | `extract_document`, `chunk_document`, `DocumentQueryEmbedder`, `ReadOnlyDocumentVectorRepository`, `AdminDocumentIngestionRepository`, `run_document_ingestion` | `document_server.py`, `ingest_documents.py` | Keep |
| `backend/app/guardrails/{exceptions.py, schemas.py, patterns.py, pii.py, secrets.py, grounding.py, service.py}` | Multi-stage injection, HMAC secret, PII & citation guardrails | `GuardrailsService`, `SecretFingerprinter`, `PIIRedactor`, `RetrievalSanitizer`, `OutputGrounder`, `assess_user_input_risk` | `main.py`, routes, executor, agent, logger | Keep |
| `backend/db/*.sql` & `backend/scripts/*.py` | Admin-only Neon provisioning & document ingestion CLIs | `schema_and_seed.sql`, `document_retrieval_schema.sql`, `provision_neon_db.py`, `ingest_documents.py` | Offline DBA / Dev setup | Keep |
| `backend/data/documents/*.md` | Synthetic demonstration policy corpus | `Synthetic_Company_Leave_Policy.md`, `Synthetic_Project_Allocation_Policy.md` | `:ro` Compose mount & `document_server` | Keep |
| `backend/tests/*.py` (`36` files) & `backend/pytest.ini` | Automated unit, guardrail, MCP subprocess, & E2E verification | Offline unit/hardening suites + `-m integration` live tests | `pytest` CI / developers | Keep |
| `frontend/src/*` (`23` modules + `9` test files + CSS) | React 18 SPA, strict Zod API layer, Turnstile & UI panels | `App`, `ChatProvider`, `requestJson`, `apiSchemas`, `TurnstileWidget`, `StatusBanner`, `CitationsPanel`, `ExecutionTracePanel` | Vite build & Cloudflare Pages | Keep |
| `docs/*.md` (`13` files) & `docs/developer-guide/*.md` (`25` files) | Operational runbooks, test/acceptance reports & complete guide | Runbooks, Q&A, architecture, and Lessons `00–24` | Developers & mentor demo | Keep |

---

## 3. Guided 14-Lesson Code Reading Curriculum

Read the repository cleanly in order — each lesson takes 10–20 minutes and builds on the previous one without overwhelming your context:

### Lesson 1: How the App Boots & Wires Itself
- **Concept Goal:** Trace how environment settings construct FastAPI, middlewares, semaphores, MCP servers, and the agent in one `lifespan`.
- **Files to Read:** [`backend/app/config.py`](../../backend/app/config.py) (`L18-146`, `L238-331`), [`backend/app/main.py`](../../backend/app/main.py) (`L66-442`).
- **Guided Questions:** Why must `RequestContextAndSecurityMiddleware` be added *after* `StreamingBodyLimitMiddleware`? What happens if `GEMINI_API_KEY` is missing on startup? Why are `build_default_skill_registry` and `executor.guardrails is guardrails` checked so strictly?
- **Hands-On Exercise:** Run `.\backend\.venv\Scripts\python.exe -c "from app.main import app; print([r.path for r in app.routes])"` inside `backend/` to inspect mounted development routes vs setting `$env:APP_ENV="production"` (requires dummy prod flags or inspect `main.py` conditional branches).

### Lesson 2: ASGI Middleware, Request IDs & Body Limits
- **Concept Goal:** Understand pure ASGI middleware and why `_is_trusted_https_request()` refuses spoofed proxy headers.
- **Files to Read:** [`backend/app/middleware.py`](../../backend/app/middleware.py) (`L42-286`), [`backend/app/utils/logging.py`](../../backend/app/utils/logging.py) (`L122-382`).
- **Guided Questions:** Why inspect *both* declared `Content-Length` and incoming streamed chunks? How does `redact_sensitive()` mask API keys while still logging `total_tokens`?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_health.py tests/test_phase9b2_hardening.py -v` and read one `X-Request-ID` assertion test.

### Lesson 3: HTTP API Boundaries, Permissions & Public Abuse Protection
- **Concept Goal:** See how Turnstile preflight, token-bucket IP limits, `GlobalQuotaLimiter`, and server-side `ExecutionContext` guard every `/api/v1/agent/chat` request.
- **Files to Read:** [`backend/app/api/agent.py`](../../backend/app/api/agent.py) (`L28-126`), [`backend/app/api/dependencies.py`](../../backend/app/api/dependencies.py) (`L32-148`), [`backend/app/api/abuse_protection.py`](../../backend/app/api/abuse_protection.py) (`L68-462`).
- **Guided Questions:** Why does `TurnstileVerifier.preflight_token()` run *before* `InMemoryRateLimiter`, which runs *before* `Siteverify` HTTP POST? What error status returns if client JSON includes `"permissions": ["admin"]`?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_stage10b1_abuse_and_prod.py tests/test_stage10b2b1_global_limiter.py -v`.

### Lesson 4: Gemini SDK Isolation, Retries & Operation Limiters
- **Concept Goal:** Understand why Gemini calls sit behind `BaseLLMProvider` and `LLMService`, and why backoff jitter releases semaphores first.
- **Files to Read:** [`backend/app/llm/providers/gemini.py`](../../backend/app/llm/providers/gemini.py) (`L35-259`, `L333-394`), [`backend/app/services/llm_service.py`](../../backend/app/services/llm_service.py) (`L47-478`).
- **Guided Questions:** Why does `_compute_retry_delay()` execute outside `_run_with_llm_permit()`? Why run `count_input_tokens` before calling `embed_content`?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_llm_service.py -v`.

### Lesson 5: Structured Intent Detection & Deterministic Validation
- **Concept Goal:** Learn how `INTENT_CATALOG` constrains Gemini classification and how `validate_intent_output()` reconciles bad model outputs.
- **Files to Read:** [`backend/app/intent/catalog.py`](../../backend/app/intent/catalog.py) (`L9-240`), [`backend/app/intent/prompts.py`](../../backend/app/intent/prompts.py) (`L7-49`), [`backend/app/intent/validator.py`](../../backend/app/intent/validator.py) (`L22-154`).
- **Guided Questions:** Why does `"Show all projects"` succeed while `"Tell me about that department"` asks for clarification? Why is `is_low_confidence` decoupled from `requires_clarification`?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_intent_detection.py -v`.

### Lesson 6: Custom Skill Contracts & Registry Type Checking
- **Concept Goal:** Understand how `SkillRegistry` validates operation specs, type compatibility across `InputBinding`s, and immutability snapshots at boot.
- **Files to Read:** [`backend/app/skills/base.py`](../../backend/app/skills/base.py) (`L36-124`), [`backend/app/skills/schemas.py`](../../backend/app/skills/schemas.py) (`L19-118`), [`backend/app/skills/registry.py`](../../backend/app/skills/registry.py) (`L160-691`).
- **Guided Questions:** Why does `_is_single_type_compatible()` treat `bool` as incompatible with `int`? Why capture `SkillRegistrySnapshot` per request?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_skill_extensibility.py -v`.

### Lesson 7: Skill Selection & DAG Topological Execution
- **Concept Goal:** Trace `compare_projects_with_policy` from `SkillSelector` post-order DFS -> Kahn's sort -> `StepInputBinding` -> `ContextVar` permission gate -> `BusinessSkill`.
- **Files to Read:** [`backend/app/agent/selector.py`](../../backend/app/agent/selector.py) (`L22-192`), [`backend/app/agent/plan_validator.py`](../../backend/app/agent/plan_validator.py) (`L9-84`), [`backend/app/agent/executor.py`](../../backend/app/agent/executor.py) (`L34-411`), [`backend/app/skills/business_skill.py`](../../backend/app/skills/business_skill.py) (`L21-202`).
- **Guided Questions:** Why is `BusinessSkill.priority` set to `50` while `DatabaseSkill` and `DocumentSkill` default to `100`? What happens to `step_3` (`business`) if `step_2` (`document`) fails?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_skills_and_registry.py tests/test_agent_orchestrator.py -k "compare or dag or partial" -v`.

### Lesson 8: Orchestrator Lifecycle, Synthesis & Deterministic Fallback
- **Concept Goal:** Follow `SkillBasedAgent` across all 8 response statuses and inspect how `_build_deterministic_fallback()` protects reliability.
- **Files to Read:** [`backend/app/agent/orchestrator.py`](../../backend/app/agent/orchestrator.py) (`L39-917`).
- **Guided Questions:** Which line enforces that `executor` and `agent` share the identical `GuardrailsService` object? Why clear `sources = []` on every `"blocked"` return?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_agent_orchestrator.py tests/test_agent_api.py -v`.

### Lesson 9: MCP Actor Model, Allowlist & Subprocess Isolation
- **Concept Goal:** Master `_MCPServerActor`, AnyIO cancel-scope affinity, `+8` control queue headroom, and 1-shot read-only reconnects.
- **Files to Read:** [`backend/app/mcp/policy.py`](../../backend/app/mcp/policy.py) (`L10-120`), [`backend/app/mcp/runtime.py`](../../backend/app/mcp/runtime.py) (`L22-202`), [`backend/app/mcp/client.py`](../../backend/app/mcp/client.py) (`L108-1017`).
- **Guided Questions:** Why must `_StopCommand` enqueue safely even when `self._pending_calls == 32`? Why does `MCPClientManager` forbid auto-retrying write calls?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_mcp_client.py -v`.

### Lesson 10: Database MCP, Neon Read-Only Role & SSRF API Server
- **Concept Goal:** Inspect SQL read-only enforcement on Neon `-pooler` and DNS-pinned SSRF prevention in the optional REST server.
- **Files to Read:** [`backend/app/mcp/servers/database_server.py`](../../backend/app/mcp/servers/database_server.py) (`L49-518`), [`backend/app/mcp/servers/api_server.py`](../../backend/app/mcp/servers/api_server.py) (`L71-501`), [`backend/db/schema_and_seed.sql`](../../backend/db/schema_and_seed.sql).
- **Guided Questions:** Why set `prepare_threshold=None` for Neon `-pooler`? How does `_SSRFSafeNetworkBackend` defeat DNS rebinding?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_mcp_database_server.py tests/test_mcp_api_server.py -v`.

### Lesson 11: Document Sandbox, Parser Hardening & Hybrid RAG Pipeline
- **Concept Goal:** Trace PDF/DOCX extraction limits, TOCTOU `O_NOFOLLOW`/`fstat` file opening, deterministic chunk hashing, and `0.70`/`0.30` vector+FTS scoring.
- **Files to Read:** [`backend/app/mcp/servers/document_server.py`](../../backend/app/mcp/servers/document_server.py) (`L61-210`, `L567-760`), [`backend/app/retrieval/extractors.py`](../../backend/app/retrieval/extractors.py) (`L42-329`), [`backend/app/retrieval/chunker.py`](../../backend/app/retrieval/chunker.py) (`L18-131`), [`backend/app/retrieval/vector_store.py`](../../backend/app/retrieval/vector_store.py) (`L695-1059`).
- **Guided Questions:** How does `compute_chunk_id()` guarantee idempotent citations across re-runs? Why does `DocumentQueryEmbedder` strip synthetic demo emails before calling Gemini?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_mcp_document_server.py tests/test_semantic_retrieval_stage7c.py -v`.

### Lesson 12: Multi-Stage Guardrails, Ephemeral HMAC Secrets & Citation Grounding
- **Concept Goal:** Deep-dive every regex, HMAC fingerprint window, Luhn PII check, and `OutputGrounder` citation audit.
- **Files to Read:** [`backend/app/guardrails/patterns.py`](../../backend/app/guardrails/patterns.py) (`L88-207`), [`backend/app/guardrails/secrets.py`](../../backend/app/guardrails/secrets.py) (`L98-324`), [`backend/app/guardrails/pii.py`](../../backend/app/guardrails/pii.py) (`L29-178`), [`backend/app/guardrails/grounding.py`](../../backend/app/guardrails/grounding.py) (`L58-796`), [`backend/app/guardrails/service.py`](../../backend/app/guardrails/service.py) (`L72-717`).
- **Guided Questions:** Why does `SecretFingerprinter` generate `os.urandom(32)` at boot rather than saving secret strings in memory? How does `_validate_document_citations()` catch mixed page/section citations?
- **Hands-On Exercise:** Run `.\.venv\Scripts\python.exe -m pytest tests/test_guardrails_unit.py tests/test_guardrails_hardening_e2e.py -v`.

### Lesson 13: React SPA, Strict Zod Contracts & Turnstile UX
- **Concept Goal:** Connect FastAPI JSON outputs cleanly to React components, cold-start retries, XSS safety, and build-time Cloudflare `_headers` CSP generation.
- **Files to Read:** [`frontend/src/schemas/apiSchemas.ts`](../../frontend/src/schemas/apiSchemas.ts) (`L59-291`), [`frontend/src/api/client.ts`](../../frontend/src/api/client.ts) (`L35-175`), [`frontend/src/state/chatContext.tsx`](../../frontend/src/state/chatContext.tsx) (`L88-501`), [`frontend/src/components/TurnstileWidget.tsx`](../../frontend/src/components/TurnstileWidget.tsx), [`frontend/src/utils/securityHeaders.ts`](../../frontend/src/utils/securityHeaders.ts).
- **Guided Questions:** Why does pressing `"Stop waiting"` map to `WAIT_ABORTED` instead of claiming backend cancellation? Why clear `VITE_TURNSTILE_SITE_KEY` before running Vitest?
- **Hands-On Exercise:** Run `cd frontend; npm run typecheck; npm test`.

### Lesson 14: Containerization, Caddy TLS & Free-Tier Cloud Deployment
- **Concept Goal:** Verify how Dockerfile security (`appuser`, `a-w`, `exec`), Compose internal networks, Render memory caps, and Neon `-pooler` fit together.
- **Files to Read:** [`backend/Dockerfile`](../../backend/Dockerfile), [`frontend/Dockerfile`](../../frontend/Dockerfile), [`deploy/compose.yml`](../../deploy/compose.yml), [`deploy/caddy/Caddyfile`](../../deploy/caddy/Caddyfile), [`backend/.env.render.example`](../../backend/.env.render.example).
- **Guided Questions:** Why must `backend/Dockerfile` use `exec uvicorn ... --workers 1`? Why is `HSTS` disabled on localhost Compose yet enabled on Render?
- **Hands-On Exercise:** Run `docker compose -f deploy/compose.yml config --quiet` and `.\backend\.venv\Scripts\python.exe -m pytest tests/test_phase9b4b_deployment.py -v`.
