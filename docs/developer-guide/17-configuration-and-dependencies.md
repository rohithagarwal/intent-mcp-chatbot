# 17 — Configuration and Dependencies

> **Goal:** Master how Pydantic `Settings` validates configuration, why dev/demo/prod environment templates differ, and what every backend and frontend package does.

---

## 1. Typed Settings & Invariants (`backend/app/config.py`)

`Settings(BaseSettings)` (`L18-325`) loads variables from `backend/.env` (when present) and OS environment variables, enforcing strict invariants via Pydantic validators:

### Critical Field & Model Validators
- **Blank Secret Normalization (`normalize_empty_secret`, `L164-180`):** Empty strings `""` in `.env` templates become `None` cleanly instead of failing length validation or acting as fake secrets. All sensitive keys use `SecretStr` (`gemini_api_key`, `mcp_database_url`, `neon_admin_database_url`, `mcp_api_auth_token`, `turnstile_secret_key`, `readiness_diagnostic_token`).
- **Trusted Proxy CIDR Validation (`validate_trusted_proxy_ips`, `L207-220`):** Parses entries through `ipaddress.ip_network(..., strict=False)` at boot.
- **Production Lockdowns (`validate_production_guardrails`, `L238-293`):** When `APP_ENV == "production"`:
  - Rejects `DEBUG=true`
  - Rejects wildcard `CORS_ORIGINS` (`"*"`)
  - Refuses to disable any of: `guardrails_fail_closed`, `guardrails_pii_redaction_enabled`, `guardrails_retrieval_sanitization_enabled`, `guardrails_strict_grounding_enabled`, `guardrails_mask_synthetic_demo_in_production`
  - Requires `TURNSTILE_SECRET_KEY` if `TURNSTILE_ENABLED=true`
  - Requires `ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true` if `RETRIEVAL_INCLUDE_SYNTHETIC=true`
- **Permission Resolution (`resolve_agent_permissions`, `L320-325`):** Honors `AGENT_DEMO_PERMISSIONS` **strictly** when `app_env == "development"`; everywhere else (`production`, `staging`, `test`), uses only `AGENT_GRANTED_PERMISSIONS`.

---

## 2. Comparing the 3 Backend Environment Templates

| Setting | `.env.example` (Local Uvicorn Dev) | `.env.demo.example` (Docker Compose :8443) | `.env.render.example` (Public Render Free) |
|---|---|---|---|
| `APP_ENV` | `development` | `development` | **`production`** |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | `0.0.0.0` / `8000` (Compose override) | `0.0.0.0` / `10000` (Render `$PORT`) |
| `CORS_ORIGINS` | `http://localhost:5173`, `127.0.0.1:5173` | Includes `https://localhost:8443` | Exact `https://<site>.pages.dev` |
| `AGENT_GRANTED_PERMISSIONS` vs `_DEMO_` | Grants via `AGENT_DEMO_PERMISSIONS` | Grants via `AGENT_DEMO_PERMISSIONS` (without `api:read`) | Uses **`AGENT_GRANTED_PERMISSIONS`**, `_DEMO_=[]` |
| `MCP_ENABLED` | `false` (synthetic fallback) | `true` (Neon + `:ro` docs) | `true` + `ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true` |
| `MCP_DB_POOL_MAX_SIZE` | `5` | `3` | **`2`** (bounds 2 subprocesses to `<=4` conns) |
| `MAX_CONCURRENT_AGENT_REQUESTS` | `8` | `8` | **`4`** (fits 512 MB RAM) |
| `MAX_CONCURRENT_LLM_REQUESTS` | `12` | `12` | **`3`** |
| `LLM_OPERATION_LIMITER_ENABLED` | `false` | `false` | **`true`** (`12` gen RPM / `20` embed RPM, `retry_on_rate_limit=false`) |
| `TURNSTILE_ENABLED` / `GLOBAL_RATE_LIMIT_ENABLED` | `false` | `false` | **`true`** (`3` global RPM / `100` day, `10` IP RPM burst `4`) |
| `EXPOSE_INTENT_DETECT_IN_PRODUCTION` | N/A | N/A | **`false`** (returns `404`) |

---

## 3. Frontend Environment Variables ([`frontend/.env.example`](../../frontend/.env.example) & [`vite.config.ts`](../../frontend/vite.config.ts))

- `VITE_API_BASE_URL`: Blank (`""`) in local dev/Docker (same-origin Vite proxy or Caddy); set to `https://intent-mcp-chatbot-api.onrender.com` at Cloudflare Pages build time. Never contains secrets!
- `VITE_TURNSTILE_SITE_KEY`: Public Turnstile site key (safe in browser JS; distinct from backend `TURNSTILE_SECRET_KEY`). When set at `vite build`, `cloudflareHeadersPlugin` automatically expands `dist/_headers` CSP to allow `https://challenges.cloudflare.com`.
- `VITE_DEV_PROXY_TARGET`: Dev-only Vite proxy target (`http://127.0.0.1:8000`).

---

## 4. Dependency Breakdown

### Backend Production ([`backend/requirements-prod.txt`](../../backend/requirements-prod.txt)) vs. Dev ([`backend/requirements-dev.txt`](../../backend/requirements-dev.txt))
Why split `requirements-prod.txt` and `requirements-dev.txt` (`requirements.txt` points to `-r requirements-dev.txt`)? So the production Docker image (`backend/Dockerfile`) excludes `pytest`, `Pygments`, and test tooling, shrinking image attack surface and RAM!

| Direct Package (Pinned) | Role |
|---|---|
| `fastapi==0.165.1`, `uvicorn[standard]==0.55.0` | ASGI framework and HTTP server |
| `pydantic==2.14.4`, `pydantic-settings==2.16.4` | Strict schemas, validators, and `.env` configuration |
| `google-genai==1.75.0` | Official Gemini Developer API async client (`generate_content`, `count_tokens`, `embed_content`) |
| `mcp==2.3.0` | Official Model Context Protocol SDK (`Client`, `FastMCP`, stdio transport) |
| `psycopg==3.3.9`, `psycopg-binary==3.3.9`, `psycopg-pool==3.3.3`, `pgvector==0.4.2` | Async-friendly PostgreSQL driver, pool, and `vector(1536)` codec |
| `pypdf==6.21.4`, `python-docx==1.2.0` | PDF and DOCX extraction |
| `httpx==0.29.0` | Async HTTP client for CRM MCP (`SSRFSafeAsyncTransport`) & Turnstile verification |
| `pytest==8.4.2` *(dev only)* | Backend unit, integration, guardrail, and MCP test runner |

### Frontend ([`frontend/package.json`](../../frontend/package.json))
- **Runtime:** `react` (`^18.3.1`), `react-dom` (`^18.3.1`), `zod` (`^4.6.7`). Zero UI widget bloat, zero markdown HTML injectors!
- **Dev/Test:** `typescript` (`^5.7.3`), `vite` (`^6.2.0`), `@vitejs/plugin-react`, `vitest` (`^5.1.2`), `@testing-library/react` (`^16.2.0`), `@testing-library/user-event`, `@testing-library/jest-dom`, `jsdom`.

### Root Workspace Note ([`package.json`](../../package.json), [`neon.ts`](../../neon.ts))
- Root `package.json` holds `@neon/config` and `@neon/env` (`neon.ts`) created when linking Neon tooling to this project root; neither is imported inside Docker runtime builds or `frontend/`.

**Next:** [18 — Testing and Debugging Guide](18-testing-and-debugging.md)
