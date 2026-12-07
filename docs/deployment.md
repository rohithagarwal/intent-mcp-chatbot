# Deployment Architecture & Operations Guide

This guide covers containerized deployment with Docker Compose + Caddy for **Intent-Based AI Chatbot with MCP**, targeting verified local deployment first while keeping every setting environment-driven for future cloud hosting.

---

## 1. Prerequisites

| Requirement | Local Docker Deployment | Direct Local Dev (Without Docker) |
|---|---|---|
| **Docker** | Docker Desktop / Engine with Compose v2 (`docker compose version`) | Not required |
| **Python** | Bundled in `backend/Dockerfile` (`python:3.12-slim`) | Python 3.12+ with `.venv` |
| **Node.js** | Bundled at build time in `frontend/Dockerfile` (`node:22-alpine`) | Node.js 22+ with `npm` |
| **LLM API** | Google Gemini Developer API key (`GEMINI_API_KEY`) | Same |
| **Database** | Neon PostgreSQL project with `-pooler` DSN and read-only `intent_readonly` role (`MCP_DATABASE_URL`) | Same |

> [!IMPORTANT]
> **Runtime vs. Admin Database Credentials:** Never add `NEON_ADMIN_DATABASE_URL` to `backend/.env.demo` or any runtime container environment. `build_mcp_server_configs` in [runtime.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/runtime.py) rejects configurations where `MCP_DATABASE_URL` matches or shares a username with `NEON_ADMIN_DATABASE_URL`.

---

## 2. Container & Reverse-Proxy Architecture

```mermaid
flowchart TB
    Browser["Browser Client (https://localhost:8443)"]
    Caddy["Caddy 2.9 Alpine (tls internal, 127.0.0.1:8443 and :8080)"]
    Backend["FastAPI Backend (non-root appuser, port 8000 internal)"]
    Frontend["Nginx Unprivileged SPA (non-root, port 8080 internal)"]
    MCP_DB["database_server (stdio MCP subprocess)"]
    MCP_Doc["document_server (stdio MCP subprocess)"]
    MCP_API["api_server (optional stdio MCP subprocess)"]
    Neon["Neon PostgreSQL + pgvector (intent_readonly, -pooler TLS)"]
    Gemini["Google Gemini API (gemini-3.5-flash-lite & gemini-embedding-001)"]
    DocsVol["Host Bind Mount (backend/data/documents :ro)"]

    Browser -->|"HTTPS 443 / HTTP 8080->8443 redirect"| Caddy
    Caddy -->|"/api/*, /health, /health/ready (32 KB cap, 150s read timeout)"| Backend
    Caddy -->|"/* static bundle & HTML CSP headers"| Frontend
    Backend -->|"JSON-RPC stdio"| MCP_DB
    Backend -->|"JSON-RPC stdio"| MCP_Doc
    Backend -.->|"JSON-RPC stdio (when MCP_API_ENABLED=true)"| MCP_API
    Backend -->|"LLM chat & structured intent"| Gemini
    MCP_DB -->|"SELECT-only SQL over TLS"| Neon
    MCP_Doc -->|"Hybrid vector + FTS SQL over TLS"| Neon
    MCP_Doc -->|"Read-only corpus files"| DocsVol
    MCP_Doc -->|"Query embeddings"| Gemini
```

- **Backend container ([Dockerfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/Dockerfile)):** Multi-stage `python:3.12-slim`, installs pinned `backend/requirements-prod.txt` (zero `pytest` or dev dependencies), runs as non-root `appuser` (`UID/GID 10001`), executes a single Uvicorn worker (`--workers 1 --timeout-graceful-shutdown 30`), and launches stdio MCP subprocesses (`database_server`, `document_server`, optional `api_server`) inside the same container via `sys.executable`.
- **Frontend container ([Dockerfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/Dockerfile)):** Multi-stage `node:22-alpine` build (`npm ci && npm run build`) copied into non-root `nginxinc/nginx-unprivileged:1.27-alpine` on internal port `8080` using [default.conf](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/nginx/default.conf). No Vite dev server runs inside containers.
- **Internal network ([compose.yml](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/compose.yml)):** Bridge network `chatbot_internal` uses explicit IPv4 subnet `172.28.0.0/24` matching `TRUSTED_PROXY_IPS=["172.28.0.0/24"]`, allowing FastAPI to trust Caddy's `X-Forwarded-Proto: https`, `X-Forwarded-For`, and `X-Real-IP` headers without trusting arbitrary client proxy hops. Both `backend` and `frontend` set `no-new-privileges:true` and `cap_drop: [ALL]`.

---

## 3. Environment Variables & Secret Handling

- **Never bake `.env` files into images or pass secrets via Docker `ARG`/`ENV`.** `.dockerignore` excludes `.env`, `.env.*`, `.neon`, tests, and caches.
- **Never supply `NEON_ADMIN_DATABASE_URL` to runtime containers.** Only the restricted `SELECT`-only `MCP_DATABASE_URL` (`-pooler` + `sslmode=require`, `intent_readonly` role) is injected at runtime via `backend/.env.demo` (created locally from [backend/.env.demo.example](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/.env.demo.example) and excluded from Git).
- **Frontend bundle isolation:** `VITE_API_BASE_URL` builds empty (`""`), so browser requests use same-origin `/api/*` and `/health` paths and `frontend/dist` contains zero API keys or database credentials.
- **Pluggable identity (`ExecutionContext`):** [dependencies.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/api/dependencies.py) resolves `ExecutionContext` server-side (`AGENT_DEMO_PERMISSIONS` in `development`, `AGENT_GRANTED_PERMISSIONS` otherwise). Browser payloads/headers cannot supply or elevate permissions.

### Key Runtime Variables ([backend/.env.demo.example](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/.env.demo.example))

| Variable | Local Demo Default | Notes |
|---|---|---|
| `APP_ENV` | `development` | Uses `AGENT_DEMO_PERMISSIONS` cleanly; use `production` for hardened cloud hosting. |
| `HOST` / `PORT` | `0.0.0.0` / `8000` (Compose) | Internal container bind only; not published on host. |
| `CORS_ORIGINS` | `["https://localhost:8443",...]` | Explicit allowed origins; wildcard `*` rejected in production. |
| `TRUSTED_PROXY_IPS` | `["172.28.0.0/24"]` | Exact `chatbot_internal` bridge CIDR for Caddy proxy trust. |
| `GEMINI_API_KEY` | *(secret)* | Required for intent detection, embeddings, and synthesis. |
| `MCP_ENABLED` | `true` | Enables isolated stdio MCP servers. |
| `MCP_API_ENABLED` | `false` | Optional external CRM REST API; when `false`, `APISkill` is cleanly disabled in `SkillRegistry`. |
| `MCP_DATABASE_URL` | *(secret)* | Neon `-pooler` TLS DSN with `intent_readonly` (`SELECT`-only). |
| `MCP_DB_POOL_MAX_SIZE` | `3` (demo) / `5` (default) | With 1 Uvicorn worker and 2 DB MCP subprocesses (`database_server` + `document_server`), keeps max Neon connections bounded (`<= 6` in demo, `<= 10` at default `5`). |
| `MCP_DOCS_ROOT_DIR` | `/app/data/documents` | Bind-mounted **read-only** (`:ro`) from `backend/data/documents` with zero symlinks. |
| `SKILLS_DISABLED` | `["api"]` | Matches disabled external CRM in local demo mode. |

---

## 4. Document Storage & Permissions

- [compose.yml](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/compose.yml) mounts `../backend/data/documents` to `/app/data/documents` with **`read_only: true`** (`:ro`).
- Because [document_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/document_server.py) rejects symlinks and reparse points anywhere in the path chain, the mounted document folder must contain real files and directories (not symlinks or Kubernetes `ConfigMap` mounts) readable by UID/GID `10001` (`chmod -R a+rX backend/data/documents` on Linux hosts if needed).

---

## 5. Health Checks, Timeouts & Graceful Shutdown

- **Liveness (`/health`):** Returns HTTP `200` (`status="ok"`) when the FastAPI event loop is responsive without touching MCP subprocesses or Neon (use `/health` for Render platform health checks and browser status indicators).
- **Readiness (`/health/ready`):** Probes `database_server` and `document_server` connection pools via private `internal://readiness/pool` checks (`start_period: 35s`, `interval: 15s`, `timeout: 15s`, `retries: 5` in [compose.yml](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/compose.yml)) so Compose/Caddy waits until MCP subprocesses and Neon pools are ready before routing traffic (`restart: on-failure:5`).
- **Production Route & Diagnostic Hardening (Stage 10B-2A):**
  - When `APP_ENV=production`, `GET /health/ready` is fail-closed behind `READINESS_DIAGNOSTIC_TOKEN`: callers must pass a matching `X-Readiness-Token` header (constant-time `hmac.compare_digest` validation); missing, invalid, or unconfigured tokens return **`HTTP 404`** without executing DB probes or disclosing MCP server names/status. Never pass `READINESS_DIAGNOSTIC_TOKEN` to `frontend/`.
  - Setting `EXPOSE_INTENT_DETECT_IN_PRODUCTION=false` (default in [backend/.env.render.example](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/.env.render.example)) omits `POST /api/v1/intent/detect` in `APP_ENV=production` alongside `/docs`, `/redoc`, `/openapi.json`, and `POST /api/v1/llm/test`. Local `development` and `test` environments preserve full local diagnostics and routes.
- **Timeouts:** Backend agent deadline is `120.0s` (`AGENT_REQUEST_TIMEOUT_SECONDS`); [Caddyfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/caddy/Caddyfile) sets `response_header_timeout` and `read_timeout` to `150s` with `flush_interval -1` so long-running requests finish or hit the backend deadline cleanly without premature proxy `502`/`504`.
- **Graceful Shutdown (`SIGTERM`):** Backend uses exec-form `uvicorn` PID 1 with `--timeout-graceful-shutdown 30` and Compose `stop_grace_period: 45s`, allowing active requests and `lifespan` cleanup (`mcp_client_manager.shutdown()` + `llm_service.aclose()`) to complete cleanly before `SIGKILL`.

---

## 6. Local Compose Commands & Access

1. Create the runtime demo environment file (never commit `backend/.env.demo` or add `NEON_ADMIN_DATABASE_URL`):
   ```powershell
   Copy-Item backend\.env.demo.example backend\.env.demo
   # Edit backend\.env.demo to set GEMINI_API_KEY and restricted MCP_DATABASE_URL
   ```
2. Validate, build, and start the stack:
   ```powershell
   docker compose -f deploy/compose.yml config --quiet
   docker compose -f deploy/compose.yml up --build -d
   ```
3. Check status and logs:
   ```powershell
   docker compose -f deploy/compose.yml ps
   docker compose -f deploy/compose.yml logs -f backend
   ```
4. Access locally:
   - **Web UI (HTTPS, Caddy internal CA):** `https://localhost:8443` *(HTTP on `http://localhost:8080` redirects to HTTPS; see Section 7 for trusting Caddy's local root CA)*
   - **Health / Readiness:** `https://localhost:8443/health` and `https://localhost:8443/health/ready`
5. Stop cleanly (verifying graceful `SIGTERM` shutdown):
   ```powershell
   docker compose -f deploy/compose.yml down
   ```

---

## 7. Trusting Caddy's Local Root CA (Optional)

In local Docker Compose, Caddy uses `tls internal`, which generates an internal Certificate Authority stored in the `caddy_data` volume. Browsers show a certificate warning until you accept the warning for the session or export and trust Caddy's root certificate on your workstation:

```powershell
# Export Caddy's local internal CA certificate after the stack is running
docker compose -f deploy/compose.yml cp caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-local-root.crt

# Windows: import temporarily into CurrentUser Root store (removable via certmgr.msc)
Import-Certificate -FilePath .\caddy-local-root.crt -CertStoreLocation Cert:\CurrentUser\Root
Remove-Item .\caddy-local-root.crt
```

---

## 8. Troubleshooting

| Symptom | Likely Cause | Resolution |
|---|---|---|
| Backend fails startup with `MCPConfigurationError` mentioning admin DSN | `NEON_ADMIN_DATABASE_URL` or admin role placed in `backend/.env.demo` | Remove `NEON_ADMIN_DATABASE_URL` from `backend/.env.demo`; set `MCP_DATABASE_URL` to the `intent_readonly` `-pooler` DSN. |
| `GET /health/ready` returns `503` during cold start | Neon compute waking from scale-to-zero or MCP subprocess still warming up | Wait up to `35s` (`start_period`) for Compose healthcheck retries; inspect `docker compose -f deploy/compose.yml logs backend`. |
| Chat returns HTTP `429` (`LLM provider rate limit exceeded`) | Rapid back-to-back queries hitting Gemini free-tier RPM limits | Wait `5-10s` between requests during live demos. |
| `document_server` fails readiness or refuses document read | Symlink inside `backend/data/documents` or host file permissions unreadable by UID `10001` | Remove symlinks/reparse points and ensure files are regular readable files under `backend/data/documents`. |
| Browser shows `ERR_CERT_AUTHORITY_INVALID` on `https://localhost:8443` | Caddy `tls internal` root CA is not trusted by OS/headless browser | Proceed past the localhost warning in interactive browsers or trust `root.crt` per Section 7. |
| Frontend displays API call errors or CORS failure in dev | Wrong `VITE_API_BASE_URL` in Vite dev or missing origin in `CORS_ORIGINS` | In Compose, leave `VITE_API_BASE_URL=""` so requests use same-origin `/api/*`; in local dev, match Vite URL (`http://localhost:5173`). |

---

## 9. Cloud Readiness Limitations (Deferred Beyond Stage 9D)

- Local `localhost` internal TLS omits HSTS so `http://localhost:5173` Vite dev remains usable; public cloud deployment must configure real DNS + ACME TLS (`APP_ENV=production`, `HTTPS_ENFORCED=true`).
- Single-worker (`--workers 1`) Compose relies on in-process concurrency semaphores and single-host `:ro` document storage; multi-instance horizontal scaling requires external rate limiting and shared read-only corpus distribution.
- Controlled demo permissions remain configured until organizational identity (SSO / API gateway auth) is plugged into `get_request_execution_context`.

---

## 10. Public Free-Tier Deployment & Quota Controls (Stage 10B-1 / 10B-2)

For public ₹0 deployment on **Cloudflare Pages Free** + **Render Free Docker Web Service (512 MB RAM, 1 worker)** + **Neon Free PostgreSQL** + **Gemini Developer API**, apply [`.env.render.example`](../backend/.env.render.example) and verify the limits below:

- **Application & Edge Abuse Protection:**
  - Cloudflare Turnstile verification runs on `POST /api/v1/agent/query` before global quota consumption; invalid/missing tokens fail with HTTP `403`.
  - Per-IP in-memory rate limiting (`RATE_LIMIT_ENABLED=true`) bounds individual clients (Render `X-Forwarded-For` rightmost-untrusted resolution when `TRUSTED_PROXY_IPS` matches platform CIDRs).
  - `GlobalQuotaLimiter` enforces **3 accepted user requests per trailing 60-second rolling window** and a **best-effort per-process UTC-day cap of 100 requests**.
- **Provider-Operation Limiters (`LLMService`):**
  - Independent rolling 60-second limiters meter every provider API attempt (including retries): **`LLM_GENERATION_RPM=12`** (generation calls) and **`LLM_EMBEDDING_RPM=20`** (embeddings inside `document_server`, which receives `LLM_OPERATION_LIMITER_ENABLED`, `LLM_EMBEDDING_RPM`, `LLM_RETRY_ON_RATE_LIMIT`, `LLM_MAX_RETRIES`, and `MAX_CONCURRENT_LLM_REQUESTS` cleanly without `NEON_ADMIN_DATABASE_URL`).
  - `LLM_RETRY_ON_RATE_LIMIT=false` prevents retry amplification on upstream HTTP `429` or local limiter rejections; `LLM_MAX_RETRIES=1` and `MAX_CONCURRENT_LLM_REQUESTS=3` bound transient `5xx`/timeout retries.
- **Process Reset & AI Studio Quotas:**
  - All in-memory rolling windows, concurrency semaphores, and the `100`/UTC-day process budget reset whenever the Render Free container sleeps (`15m` inactivity), restarts, or redeploys — they are **not durable across restarts or multiple replicas**.
  - **Authoritative Gemini limits live in Google AI Studio / Google Cloud quotas**, not inside this application; verify current project RPM/TPM/RPD limits before enabling public traffic.
- **Demo Boundaries & Data Safety:**
  - Render Free / Cloudflare Pages Free / Neon Free offer **no production uptime SLA** (cold starts can take up to ~60-90s; the frontend retries cold-start transient failures over ~90s with waking status and manual retry).
  - CRM / External API MCP remains **disabled** (`MCP_API_BASE_URL` unset), `EXPOSE_INTENT_DETECT_IN_PRODUCTION=false`, `GET /health/ready` requires `READINESS_DIAGNOSTIC_TOKEN` (`404` otherwise), and only **synthetic demonstration data** is permitted.

