# 18 — Testing and Debugging Guide

> **Goal:** Run all backend and frontend automated test suites cleanly without calling paid APIs by mistake, understand what every test suite verifies, and debug common failures fast.

---

## 1. Running Backend Tests Safely (`pytest`)

Notice [`backend/pytest.ini`](../../backend/pytest.ini):
```ini
[pytest]
pythonpath = .
testpaths = tests
addopts = -m "not integration"
```
By default, **`pytest` skips live external integration tests** (`-m "not integration"`) so offline runs never spend Gemini quotas or require live Neon network access.

```powershell
# Run full offline backend suite (fast, zero network/LLM cost)
cd backend
.\.venv\Scripts\python.exe -m pytest -q

# Run live Gemini + Neon integration suite ONLY when .env has real credentials
.\.venv\Scripts\python.exe -m pytest -m integration -v
```

### Backend Test Map by Architectural Layer (`backend/tests/`, 34 test modules)

| Domain | Test Modules | What They Verify |
|---|---|---|
| **Health, Middleware, Config & Logging** | `test_health.py`, `test_phase9b2_hardening.py`, `test_phase9b3a_hardening.py`, `test_phase9b3b_hardening.py`, `test_phase9b4a_hardening.py` | Security headers, trusted proxy CIDR HSTS, streaming 32 KiB limit (`413`), concurrency semaphores, sanitized 500s, JSON log redaction. |
| **LLM & Gemini Abstraction** | `test_llm_service.py`, `test_llm_api.py` | Provider factory, `SecretStr`, `GeminiProvider` (`vertexai=False`), backoff/jitter outside semaphores, `/api/v1/llm/test` dev-only gate. |
| **Intent Detection & API** | `test_intent_detection.py`, `test_intent_api.py` | `INTENT_CATALOG` completeness, `temperature=0.0`, broad vs ambiguous queries, unresolved pronouns, privacy-safe logs, `POST /api/v1/intent/detect`. |
| **Skills, Registry & Custom Agent** | `test_skills_and_registry.py`, `test_skill_extensibility.py`, `test_agent_orchestrator.py`, `test_agent_api.py` | Contract validation, DAG topological sort, cycle detection, `StepInputBinding` type checks, deny-by-default permissions, fallback synthesis, HTTP 422 on client permissions. |
| **MCP Client & Subprocesses** | `test_mcp_client.py`, `test_mcp_database_server.py`, `test_mcp_document_server.py`, `test_mcp_api_server.py`, `test_mcp_providers_and_wiring.py` | `MCPToolAllowlist`, `jsonschema`, backpressure queues, subprocess crash recovery (`os._exit(1)`), `SET TRANSACTION READ ONLY`, symlink/TOCTOU `fstat` checks, `SSRFSafeAsyncTransport` DNS pinning. |
| **RAG Extraction, Embeddings & Vector Store** | `test_document_retrieval_stage7a.py`, `test_embeddings_stage7b.py`, `test_vector_store_stage7b.py`, `test_vector_ingestion_stage7b.py`, `test_semantic_retrieval_stage7c.py` | PDF/DOCX/ZIP-bomb/XXE guards, `count_tokens <= 2000`, L2 normalization, Neon schema/FK checks, advisory locks, TOCTOU ingestion re-validation, hybrid 0.70/0.30 fusion. |
| **Guardrails & Security** | `test_guardrails_unit.py`, `test_guardrails_retrieval_protection.py`, `test_guardrails_agent_and_api.py`, `test_guardrails_hardening_e2e.py` | Unicode NFKC, tag breakouts, analytical false-positive tests, ephemeral HMAC secret fingerprinting, Luhn payment cards, `@synthetic-demo.local` dev vs prod masking, `OutputGrounder` citation mismatch checks. |
| **Public Production Hardening & Turnstile** | `test_stage10b1_abuse_and_prod.py`, `test_stage10b2a_hardening.py`, `test_stage10b2b1_global_limiter.py`, `test_stage10b2b_and_2c.py` | Turnstile preflight/replay (`403`), IP & rolling global `3` RPM/`100` day limits (`429`), rolling LLM RPM limiters, `GET /health/ready` token gate (`404`). |
| **Contracts, Deployment & E2E** | `test_frontend_contract_phase8.py`, `test_phase9b4b_deployment.py`, `test_stage9c_e2e.py` | React Zod parity, `.dockerignore`/`.gitignore`/`Dockerfile`/`compose.yml`/`Caddyfile` assertions, Compose/lifecycle checks. |

---

## 2. Running Frontend Checks (`TypeScript`, `Vitest`, `Vite Build`)

> [!IMPORTANT]
> **Windows Shell Pitfall (`VITE_*` Leakage):** Always clear `VITE_API_BASE_URL` and `VITE_TURNSTILE_SITE_KEY` in PowerShell before running `npm test`! If `VITE_TURNSTILE_SITE_KEY` is set in your shell environment, Vitest inherits it via Vite `import.meta.env` and `App.test.tsx` expects the unconfigured local mode by default.

```powershell
cd frontend
Remove-Item Env:VITE_API_BASE_URL,Env:VITE_TURNSTILE_SITE_KEY -ErrorAction SilentlyContinue
npm run typecheck
npm test
npm run build
```

### Frontend Test Map (`frontend/src/tests/`, 9 files)
- `apiSchemas.test.ts` — Strict Zod `z.strictObject` contracts & rejection of extra request fields
- `agentApi.test.ts` — API client URL formatting, `X-Request-ID`, `AbortError` -> `WAIT_ABORTED`, error status mapping
- `citations.test.ts` — Parsing `docs:` / `synthetic_demo_docs:` / `[CHK-...]` strings cleanly
- `App.test.tsx` — End-to-end UI interactions (`ChatProvider`, cold-start retries, starter chips, clear transcript)
- `CitationsAndGuardrails.test.tsx` — Citation badge rendering, blocked source suppression, guardrail summary accordion
- `ExecutionTracePanel.test.tsx` — DAG steps rendering, null token fallback (`N/A`), confidence `"Indicative Only"` label
- `SecurityAndXss.test.tsx` — `<script>`, `<img>`, `<svg>` XSS sanitization verification & hidden permission projection
- `StatusHandling.test.tsx` — Exhaustive rendering across all 8 `AgentResponseStatus` states + `ErrorBanner` retry
- `stage10b1Cloudflare.test.tsx` — Turnstile widget token/reset flow & build-time `buildCloudflareHeadersFile()` CSP checks

---

## 3. Common Debugging Checklist

| Symptom | First Place to Check |
|---|---|
| **`HTTP 403`** `"Bot verification challenge failed or missing"` | Frontend sent missing/expired/replayed `X-Turnstile-Token` (remember tokens are single-use!). |
| **`HTTP 422`** on `/api/v1/agent/chat` | Query exceeded `4000` chars, blank after normalization, or payload sent extra disallowed JSON keys (`extra="forbid"`). |
| **`HTTP 404`** on `/health/ready` or `/docs` or `/api/v1/intent/detect` | Running with `APP_ENV=production` where readiness needs `X-Readiness-Token` and dev/diagnostic routes are disabled cleanly. |
| **`HTTP 503`** `"Skill-Based Agent is unavailable"` | `GEMINI_API_KEY` missing/empty in `.env` during `lifespan` startup. |
| **`MCPConfigurationError`** at startup | `NEON_ADMIN_DATABASE_URL` leaked into runtime env or shares username with `MCP_DATABASE_URL`, or missing `?sslmode=require`. |
| **Frontend shows `"Backend Unreachable"` / waking countdown** | Backend on Render Free is cold-starting (`~60-90s`) or `uvicorn` isn't running locally on `:8000`. |
| **`status="completed"` with `"Deterministic fallback"` badge** | Gemini hit `429` or `OutputGrounder` caught an ungrounded ID/citation, so `_build_deterministic_fallback()` rendered safe retrieved facts. |

**Next:** [19 — Deployment Architecture](19-deployment-architecture.md)
