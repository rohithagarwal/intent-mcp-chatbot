# 19 — Deployment Architecture

> **Goal:** Understand how the application runs in **two environments**: (1) Local 3-container Docker Compose + Caddy (`https://localhost:8443`), and (2) Public ₹0 cloud deployment on Cloudflare Pages + Render Free + Neon Free.

---

## 1. Deployment Architecture Diagram (Local Docker vs. Public Cloud)

```mermaid
flowchart TB
    subgraph Local["Mode A: Local Docker Compose (deploy/compose.yml)"]
        LBrowser["Browser (https://localhost:8443)"]
        LCaddy["Caddy 2.9 Alpine (tls internal, 127.0.0.1:8443 / :8080)"]
        LFE["Nginx Unprivileged Container (:8080, non-root UID 101)"]
        LBE["FastAPI Container (:8000, non-root appuser UID 10001, --workers 1)"]
        LDocs["Host Bind Mount (backend/data/documents :ro)"]

        LBrowser --> LCaddy
        LCaddy -->|"/*"| LFE
        LCaddy -->|"/api/* /health /health/ready"| LBE
        LBE --- LDocs
    end

    subgraph Cloud["Mode B: Public Free-Tier Cloud Deployment"]
        CUser["Public Browser"]
        CF["Cloudflare Pages Free (Static Dist + _headers CSP + Turnstile)"]
        CFChallenge["Cloudflare Turnstile (challenges.cloudflare.com)"]
        Render["Render Free Docker (512 MB RAM, 0.1 CPU, --workers 1, 15m sleep)"]
        Neon[("Neon Free PostgreSQL 18.7 (demo-public, intent_readonly, -pooler)")]
        Gem["Google Gemini Developer API (gemini-3.5-flash-lite & embedding-001)"]

        CUser -->|"HTTPS Static Assets"| CF
        CUser <-->|"Bot Challenge"| CFChallenge
        CUser -->|"HTTPS CORS POST + X-Turnstile-Token"| Render
        Render <-->|"Siteverify HTTPS"| CFChallenge
        Render -->|"TLS SQL / Hybrid RAG"| Neon
        Render -->|"HTTPS API"| Gem
    end
```

---

## 2. Container Hardening (`backend/Dockerfile`, `frontend/Dockerfile`, `deploy/compose.yml`)

### Backend Container ([`backend/Dockerfile`](../../backend/Dockerfile))
- **Multi-stage `python:3.12-slim`:** Builder installs strictly `backend/requirements-prod.txt` into `/opt/venv` (excluding `pytest`/dev tools).
- **Non-root & Read-Only Code:** Creates `appuser` (`UID/GID 10001`), copies `backend/app` and `backend/data/documents`, and runs `chmod -R a-w /app/app /app/data/documents` so runtime compromises cannot overwrite Python modules or policy docs!
- **PID 1 Signal Handling (`L51`):** Uses `exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --timeout-graceful-shutdown 30 --no-server-header`. Running via `exec` puts Uvicorn directly at PID 1 so Render/Docker `SIGTERM` triggers `lifespan` shutdown cleanly (`mcp_manager.shutdown()` + `llm_service.aclose()`).

### Frontend Container ([`frontend/Dockerfile`](../../frontend/Dockerfile)) & Nginx ([`deploy/nginx/default.conf`](../../deploy/nginx/default.conf))
- **Multi-stage `node:22-alpine` -> `nginxinc/nginx-unprivileged:1.27-alpine`:** Compiles TypeScript + Vite into static `/usr/share/nginx/html` served as UID `101` on port `8080`, caching hashed `/assets/*` for 1 year (`immutable`) and serving `index.html` with `Cache-Control: no-cache`.

### Compose Isolation ([`deploy/compose.yml`](../../deploy/compose.yml)) & Caddy ([`deploy/caddy/Caddyfile`](../../deploy/caddy/Caddyfile))
- Internal bridge network `chatbot_internal` (`172.28.0.0/24`) matches `TRUSTED_PROXY_IPS=["172.28.0.0/24"]`, allowing Caddy -> FastAPI `X-Forwarded-Proto: https` verification without opening backend/frontend directly to the host network.
- Both app containers drop Linux capabilities (`cap_drop: [ALL]`) and set `no-new-privileges:true`.
- Caddy omits HSTS locally (`localhost`) so local Vite dev (`http://localhost:5173`) isn't forced onto HTTPS by browser HSTS caches, whereas Render (`APP_ENV=production`, `HTTPS_ENFORCED=true`) emits `Strict-Transport-Security: max-age=31536000`.

---

## 3. Public Cloud Hosting Architecture (Verified in Stage 10D)

| Layer | Live Resource | Key Runtime Behavior |
|---|---|---|
| **Frontend (`intent-mcp-chatbot.pages.dev`)** | Cloudflare Pages Free | Serves Vite static bundle + build-time `dist/_headers` CSP allowing Render backend origin & Turnstile. |
| **Backend (`intent-mcp-chatbot-api.onrender.com`)** | Render Free Docker (`Ohio`) | Built directly from `backend/Dockerfile`; `512 MB` RAM (`~91.8 MiB` idle, `~291.6 MiB` peak); sleeps after `15m` inactivity (`~60-90s` cold start handled by frontend retry UI). |
| **Database (`demo-public`)** | Neon Free PostgreSQL `18.7` + `pgvector 0.8.7` | Pooled `-pooler` TLS endpoint using `intent_readonly` (`SELECT`-only). Scales to zero after `5m` inactivity (`~1-3s` wake). |
| **Secrets & Safety** | Render Encrypted Env Vars | Holds `GEMINI_API_KEY`, `MCP_DATABASE_URL`, `TURNSTILE_SECRET_KEY`, `READINESS_DIAGNOSTIC_TOKEN`. **Zero** `NEON_ADMIN_DATABASE_URL`, **zero** CRM credentials. |

For exact local run commands, Caddy root cert installation, and live operational verification results, see [`docs/deployment.md`](../deployment.md) and [`docs/final-acceptance-report.md`](../final-acceptance-report.md).

**Next:** [20 — Architecture Decisions and Tradeoffs](20-architecture-decisions-and-tradeoffs.md)
