# 03 — Backend Code Tour

> **Goal:** Navigate `backend/app/` confidently and understand startup wiring, middleware order, API endpoints, concurrency controls, and configuration validation.

---

## 1. Directory Map of `backend/`

```text
backend/
|-- .env.example / .env.demo.example / .env.render.example
|-- Dockerfile
|-- pytest.ini
|-- requirements.txt / requirements-prod.txt / requirements-dev.txt
|-- data/documents/              # 2 synthetic policy Markdown files
|-- db/                          # DDL SQL scripts (core tables + pgvector retrieval tables)
|-- scripts/                     # Offline admin CLIs (provision_neon_db.py, ingest_documents.py)
|-- tests/                       # Pytest suite (342 offline + 5 marked integration)
`-- app/
    |-- main.py                  # App factory, lifespan startup/shutdown, router & middleware wiring
    |-- config.py                # Pydantic BaseSettings & production invariants
    |-- middleware.py            # RequestContext/SecurityHeaders, StreamingBodyLimit, ExceptionSanitizer
    |-- api/                     # FastAPI routers, abuse protection, DI, concurrency permits
    |-- models/                  # API request/response Pydantic contracts
    |-- llm/                     # BaseLLMProvider, GeminiProvider, factory, typed exceptions
    |-- services/                # LLMService (retry/RPM/concurrency) & IntentService
    |-- intent/                  # INTENT_CATALOG, prompts, detector, validator, schemas
    |-- agent/                   # SkillBasedAgent, SkillSelector, plan_validator, SkillExecutor
    |-- skills/                  # BaseSkill, ContextVar, SkillRegistry, 4 skills, providers/
    |-- mcp/                     # MCPClientManager, _MCPServerActor, allowlist, runtime, 3 servers
    |-- retrieval/               # Extractors, normalizer, chunker, query_embedder, vector_store, ingestion
    |-- guardrails/              # GuardrailsService, injection patterns, PII, secrets, OutputGrounder
    `-- utils/logging.py         # JSON structured logger + recursive redactor
```

---

## 2. Application Startup & Shutdown (`backend/app/main.py`)

Execution starts when Uvicorn loads `app = create_app()` at [`backend/app/main.py:L442`](../../backend/app/main.py#L442).

### `create_app()` (`L334-L439`)
1. Calls `configure_logging(settings.log_level)` and creates an early `bootstrap_guardrails = create_guardrails_service(settings)` solely to attach `set_log_redactors(...)` *before* any startup logs emit (`L341-L346`).
2. Computes `docs_enabled = settings.app_env != "production" or settings.expose_docs_in_production` (`L349-L353`) so `/docs`, `/redoc`, and `/openapi.json` return 404 in production by default.
3. Instantiates `FastAPI(..., max_body_size=None, lifespan=lifespan)` (`L354-L362`) and overrides `get_settings` to return the injected `Settings` instance (`L368`).
4. Registers `global_server_error_handler` (`L377-L402`) returning sanitized HTTP 500 JSON with `apply_security_headers()`.
5. Attaches ASGI middlewares (`L411-L428`) and mounts routers (`L430-L438`):
   - Always mounts `health_router` and `agent_router`.
   - Mounts `intent_router` (`POST /api/v1/intent/detect`) unless in production with `expose_intent_detect_in_production=False`.
   - Mounts `llm_router` (`POST /api/v1/llm/test`) **strictly** when `app_env == "development"`.

### `lifespan()` (`L117-L331`)
FastAPI executes `lifespan` once on boot (before serving traffic) and its `finally` block on `SIGTERM`:

1. **Production Fail-Closed Checks (`L135-L148`):** In `production`, if `mcp_enabled=False` and partial MCP settings exist (or `allow_synthetic_providers_in_production=False`), startup aborts immediately with `MCPConfigurationError`.
2. **State & Abuse Protection Init (`L170-L216`):** Sets up `trusted_proxy_networks`, `InMemoryRateLimiter`, `GlobalQuotaLimiter`, `TurnstileVerifier` (if `turnstile_enabled` & key set), and two route semaphores (`agent_concurrency_semaphore`, `intent_concurrency_semaphore`).
3. **MCP Subprocess Boot (`L218-L231`):** If `settings.mcp_enabled`, builds `MCPClientManager` via `create_mcp_client_manager()` and calls `await mcp_manager.startup()`, spawning `database_server`, `document_server`, and optionally `api_server`.
4. **Skill Registry Construction (`build_default_skill_registry`, `L66-L113`, called at `L233`):** Wires `MCP*DataProvider` (or `Synthetic*DataProvider` when `mcp_enabled=False`), registers `DatabaseSkill`, `APISkill`, `DocumentSkill`, and `BusinessSkill`, disables `"api"` automatically if `mcp_api_enabled=False`, applies `skills_enabled`/`skills_disabled`, and runs `registry.validate_all()`.
5. **LLM, Services, Guardrails, Agent (`L235-L281`):** Instantiates `GeminiProvider` -> `LLMService` -> `IntentService` -> full `GuardrailsService` (updating log redactors with secret fingerprints + PII redactor) -> `SkillExecutor` (`require_guardrails=(app_env == "production")`) -> `SkillBasedAgent`. If `GEMINI_API_KEY` is missing (`LLMConfigurationError`), `/health` still boots degraded and `/api/v1/agent/chat` returns HTTP 503 cleanly.
6. **Ordered Shutdown (`L284-L331`):** Nulls state references, resets log redactors, and independently closes `turnstile_verifier.aclose()`, `mcp_manager.shutdown()`, and `llm_service.aclose()` inside isolated `try/except` blocks logging only exception class names.

---

## 3. ASGI Middleware Stack Order (`backend/app/middleware.py`)

Remember Starlette applies `.add_middleware()` in **last-added = outermost** order! Inspect [`main.py:L411-L428`](../../backend/app/main.py#L411-L428):

```text
Incoming Request
  -> [4] RequestContextAndSecurityMiddleware  (outermost: sets X-Request-ID, injects security headers + timing logs on EVERY response including 413/CORS/500)
       -> [3] CORSMiddleware                  (handles OPTIONS preflight & Access-Control-Allow-Origin)
            -> [2] StreamingBodyLimitMiddleware (rejects Content-Length conflicts -> 400, >32KiB declared/streamed -> 413)
                 -> [1] UnhandledExceptionSanitizerMiddleware (catches uncaught errors before response starts -> generic 500 JSON)
                      -> FastAPI Router
```

### Why `RequestContextAndSecurityMiddleware` Must Be Outermost
Because even early rejections from `StreamingBodyLimitMiddleware` (`413`) or `CORSMiddleware` need the correlation `X-Request-ID`, `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, and (in production over confirmed HTTPS) `Strict-Transport-Security`.

### How `_is_trusted_https_request()` (`middleware.py:L42-L71`) Avoids Header Spoofing
It returns `True` if `settings.https_enforced` is `True` or `scope["scheme"] == "https"`. Otherwise, it inspects `X-Forwarded-Proto: https` **only if** `trusted_networks` is configured AND the TCP socket peer IP belongs to `trusted_networks`. External callers cannot fake `X-Forwarded-Proto: https`.

---

## 4. API Routers & Dependency Injection (`backend/app/api/`)

| Router File | Endpoints | Guards & Dependencies |
|---|---|---|
| [`health.py`](../../backend/app/api/health.py) | `GET /health` (`L21-35`), `GET /health/ready` (`L54-151`) | `/health/ready` returns **`HTTP 404`** in `production` unless `X-Readiness-Token` matches `readiness_diagnostic_token` via `hmac.compare_digest` (`_is_authorized_readiness_request`, `L38-51`). |
| [`agent.py`](../../backend/app/api/agent.py) | `GET /api/v1/agent/skills` (`L50-60`), `POST /api/v1/agent/chat` (`L63-126`) | Enforces `enforce_public_abuse_protection`, `agent_concurrency_semaphore`, `get_request_execution_context`, and `agent_request_timeout_seconds` (`asyncio.wait_for`). Maps `MCPBackpressureError` -> `503`, `IntentInputError` -> `422`, `PlanValidationError` -> `500`, `LLMError` -> `map_llm_error_to_http`. |
| [`intent.py`](../../backend/app/api/intent.py) | `POST /api/v1/intent/detect` (`L37-119`) | Zero-permission `ExecutionContext`; abuse protection + `intent_concurrency_semaphore`; runs `guardrails.screen_input` directly before `intent_service.detect_intent`. |
| [`llm.py`](../../backend/app/api/llm.py) | `POST /api/v1/llm/test` (`L18-68`) | Mounted only when `app_env == "development"`; directly tests `LLMService` text/structured modes. |

### Key Shared Dependency Functions (`backend/app/api/dependencies.py`)
- **`get_request_execution_context()` (`L44-L61`):** Calls custom `app.state.execution_context_resolver` if registered (SSO seam), else falls back to `resolve_demo_execution_context()` (`settings.resolve_agent_permissions()`, which ignores `AGENT_DEMO_PERMISSIONS` outside `development`). Client payloads/headers are ignored.
- **`acquire_route_concurrency_permit()` (`L73-L93`):** Fast-fails with `HTTP 503` + `Retry-After: 2` if `asyncio.Semaphore.acquire()` waits longer than `0.25s`. Always paired with `try ... finally: sem.release()`.
- **`map_llm_error_to_http()` (`L118-L148`):** Maps `LLMConfigurationError` -> `503`, `LLMRateLimitError` -> `429`, `LLMTimeoutError` -> `504`, and `LLMAuthenticationError`/`LLMMalformedResponseError`/`LLMError` -> `502` using sanitized generic text.

---

## 5. Logging & Secret Sanitization (`backend/app/utils/logging.py`)

1. **`StructuredJsonFormatter` (`L303-L340`):** Outputs single-line JSON containing `timestamp`, `level`, `logger`, `message`, `request_id` (from `ContextVar`), plus `extra` metadata and `exception` summary.
2. **`redact_sensitive()` (`L202-L283`):** Recursively traverses dicts/lists/tuples/exceptions up to depth `12` and `200` items. Keys matching markers like `api_key`, `password`, `token`, `dsn`, `secret`, `authorization` become `"***REDACTED***"` — while explicitly sparing safe integer telemetry keys (`_SAFE_TELEMETRY_KEYS`: `prompt_tokens`, `completion_tokens`, `total_tokens`, `max_output_tokens`).
3. **`set_log_redactors()` (`L122-L132`):** Wires `GuardrailsService`'s HMAC `SecretScanner` and `PIIRedactor` into every log line (and falls back to regex `_fallback_scrub_text` during early startup/error handling).
4. **`configure_mcp_subprocess_logging()` (`L361-L382`):** Used by MCP child processes to force all Python logging strictly to **`sys.stderr`**, keeping **`sys.stdout` 100% pure for JSON-RPC messages**.

**Next:** [04 — LLM and Gemini](04-llm-and-gemini.md)
