# Stage 10D Final Acceptance Report

> **Project:** Intent-Based AI Chatbot with MCP  
> **Date:** 2026-12-07  
> **Scope:** Public free-tier demonstration deployment using synthetic data only (NOT enterprise production).

---

## 1. Live Deployment Summary

| Layer | Platform / Resource | Verified Target |
|---|---|---|
| **Frontend** | Cloudflare Pages Free | `https://intent-mcp-chatbot.pages.dev` (deployment `6d4b5099-667b-45f7-aa02-a370c55cc31f`) |
| **Bot Protection** | Cloudflare Turnstile (`managed`, `chat_query`) | Widget `intent-mcp-chatbot` (`sitekey: 0x4AAAAAAGjwtjOoui4kNVCx`, allowed host `intent-mcp-chatbot.pages.dev`) |
| **Backend API** | Render Free Docker Web Service | `https://intent-mcp-chatbot-api.onrender.com` (`intent-mcp-chatbot-api`, `Ohio (US East)`, `512 MB` RAM, `--workers 1`) |
| **Database** | Neon Free PostgreSQL 18.7 (`pgvector 0.8.7`) | Project `fragrant-frog-32810403`, permanent branch `demo-public` (`br-fancy-math-bdwgfw9x`), pooled `-pooler` (`ep-rough-sun-bd1igsdb-pooler.c-8.us-east-2.aws.neon.tech`), `intent_readonly` role |
| **LLM & Embeddings** | Google Gemini Developer API | `gemini-3.5-flash-lite` (generation), `gemini-embedding-001` (`1536`-dim query embeddings) |
| **Source Repository** | GitHub (`main` branch) | `https://github.com/rohithagarwal/intent-mcp-chatbot` |

---

## 2. Verification Split: Automated vs. User Manual Acceptance

Because Cloudflare Turnstile runs in `mode: "managed"` and enforces interactive human verification against headless automation (`BOT_CHECK_DETECTED`), verification was completed across two complementary, explicitly distinguished channels without weakening security controls:

### A. Automated Live Infrastructure, Security & Regression Checks
1. **Frontend & Security Headers (`https://intent-mcp-chatbot.pages.dev`):**
   - `GET /` returned `HTTP 200` (`275.7 ms`), SPA deep-link fallback `/deep/route/check` returned `HTTP 200`.
   - Static bundle assets (`index-*.js`, `index-*.css`) loaded with `HTTP 200`.
   - `dist/_headers` enforced strict CSP (`default-src 'self'`, `script-src 'self' https://challenges.cloudflare.com`, `connect-src 'self' https://intent-mcp-chatbot-api.onrender.com https://challenges.cloudflare.com`, `frame-src https://challenges.cloudflare.com`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
   - Live JS bundle scan confirmed presence of `https://intent-mcp-chatbot-api.onrender.com` and public site key `0x4AAAAAAGjwtjOoui4kNVCx` and **zero** backend secrets, tokens, or database hosts (`FRONTEND_BUNDLE_LEAKS=[]`).
2. **Backend Availability, Concurrency & Hardening (`https://intent-mcp-chatbot-api.onrender.com`):**
   - `GET /health` returned `HTTP 200` (`474.1 ms` first probe, `307.2 ms` warm probe) with minimal JSON metadata and HSTS `max-age=31536000`.
   - `5` concurrent `GET /health` probes all succeeded with `HTTP 200` (`955.5–978.1 ms`).
   - `GET /api/v1/agent/skills` returned `HTTP 200` showing `api` (`enabled: false`), and `business`, `database`, `document` (`enabled: true`).
   - Unauthenticated `GET /health/ready` and wrong-token `GET /health/ready` returned **`HTTP 404`**.
   - Authenticated `GET /health/ready` (`X-Readiness-Token`) returned **`HTTP 200`** with `"status": "ready"`, `"guardrails": "ok"`, `"skill_registry": "ok"`, `"llm": "ok"`, `"mcp": "ok"`, `"database": "ok"`, `"database_server": "ok"`, `"document_server": "ok"`, `"api_server": "disabled"`.
   - Production-disabled routes (`GET /docs`, `GET /redoc`, `GET /openapi.json`, `GET /api/v1/llm/test`, `POST /api/v1/intent/detect`) all returned **`HTTP 404`**.
   - `OPTIONS /api/v1/agent/chat` CORS preflight allowed `https://intent-mcp-chatbot.pages.dev` (`200`, `Access-Control-Allow-Origin` present) and rejected `https://evil.example.com` (`400`, header omitted).
   - Oversized request (`40 KB`) rejected by `StreamingBodyLimitMiddleware` (`HTTP 413`).
   - `POST /api/v1/agent/chat` without `X-Turnstile-Token` and with invalid `X-Turnstile-Token` both returned **`HTTP 403`** before reaching agent execution or consuming global quota.
3. **Neon `demo-public` Read-Only Verification:**
   - Verified `intent_readonly` connected cleanly over `ep-rough-sun-bd1igsdb-pooler.c-8.us-east-2.aws.neon.tech` (`sslmode=require`) with exact row counts: `departments` (`3`), `employees` (`3`), `projects` (`4`), `tasks` (`3`), `documents` (`2`), `document_chunks` (`4`).
   - Verified `has_table_privilege('intent_readonly', ...)` is `SELECT=true` only (`INSERT/UPDATE/DELETE/TRUNCATE = false` across all 6 tables) and transaction-level `SET TRANSACTION READ ONLY` blocked `INSERT`/`DELETE`/`TRUNCATE` (`ReadOnlySqlTransaction`).
4. **Local Test Suites & Container Validation:**
   - Backend full suite (`pytest -q`): `342 passed, 5 deselected` (integration tests deselected by default `pytest.ini`).
   - Frontend checks (`typecheck`, `vitest run`, `vite build`): `39 passed` across `9` test files, clean production build.
   - Docker production image (`backend/Dockerfile`, `--memory=512m`): idle memory `91.84 MiB / 512 MiB` (Stage 10B-1 live concurrent DB/doc MCP peak `291.6 MiB / 512 MiB`).

### B. User-Performed Live Interactive Browser Acceptance (`https://intent-mcp-chatbot.pages.dev`)
- Confirmed Turnstile interactive verification (`mode: "managed"`), live browser query submission, grounded multi-skill/database/document results (e.g., `PRJ-201`–`PRJ-204` from `synthetic_demo_database:projects`), clarification handling, prompt injection refusal, disabled API skill enforcement, and `HTTP 429` global rate-limit behavior.
- User reported that **all manual public acceptance test cases passed**.

---

## 3. Defects Found & Fixed During Stage 10D

| Severity | Finding | Fix Applied & Verified |
|---|---|---|
| Low / UI | Turnstile defaulted to OS `theme: "auto"` (dark box on light canvas), and `.header-bar`, `.turn-meta`, `.citation-raw-row`, and `.turnstile-box` lacked mobile flex wrapping / overflow containment at narrow (`390px`) widths. | Set `theme: "light"` in [TurnstileWidget.tsx](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/components/TurnstileWidget.tsx) and added wrapping, `.turnstile-box` constraints, and `@media (max-width: 600px)` rules in [app.css](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/styles/app.css); re-ran `typecheck`, `39` Vitest tests, `vite build`, and redeployed Cloudflare Pages (`6d4b5099`). |

---

## 4. Known Limitations & Remaining Risks

- Free-tier non-SLA hosting (`Render Free` `15m` sleep, `Neon Free` `5m` scale-to-zero, Cloudflare Pages Free, Gemini Free quotas).
- In-memory rate-limit counters (`10` RPM/IP, `3` RPM global, `100`/UTC-day process budget, `12` gen / `20` embed LLM RPM) reset whenever Render sleeps or restarts.
- `TRUSTED_PROXY_IPS=[]` keeps proxy header forwarding fail-closed against spoofing, meaning public visitors share the Render proxy peer bucket behind `RATE_LIMIT_ENABLED` while still protected by Turnstile + `GLOBAL_RATE_LIMIT_RPM=3`.
- Automated browser end-to-end tests on `https://intent-mcp-chatbot.pages.dev` stop at Cloudflare Turnstile (`BOT_CHECK_DETECTED`), which is intentional anti-bot behavior.
- Full limitations and enterprise gap list are documented in [production-limitations.md](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/docs/production-limitations.md).
