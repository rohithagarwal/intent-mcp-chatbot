# Known Limitations & Deferred Scope

This document transparently distinguishes implemented safeguards from demonstration-mode boundaries and future enterprise work.

---

## 1. Current Technical Limitations

- **In-memory rate limiting & best-effort quotas (Stage 10B-1 / 10B-2B):** When enabled, `InMemoryRateLimiter` (per-IP), `GlobalQuotaLimiter` (`3` requests per trailing `60s`, `100` UTC-day best-effort process budget), and `LLMService` operation limiters (`12` generation RPM, `20` embedding RPM, propagated into `document_server`) live strictly in the single Uvicorn/MCP process RAM. All counters reset whenever a free-tier Render container sleeps (`15m` inactivity), crashes, or redeploys, distributed clients can bypass single-IP buckets unless `TRUSTED_PROXY_IPS` matches platform proxy CIDRs, and **Google AI Studio holds the authoritative project-level Gemini quotas** (check AI Studio before public sharing). Turnstile + layered in-process limiting raise the bar substantially on a ₹0 public demo, **but do not provide durable multi-instance quotas or full DDoS immunity**.
- **Single Uvicorn worker process:** [compose.yml](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/compose.yml) runs Uvicorn with `--workers 1`. Concurrency semaphores (`MAX_CONCURRENT_AGENT_REQUESTS=8`, `MAX_CONCURRENT_INTENT_REQUESTS=16`, `MAX_CONCURRENT_LLM_REQUESTS=12`) and `_MCPServerActor` stdio queues are in-process rather than distributed across replicas.
- **Read-only query scope:** All database tables and document tools are strictly read-only (`SELECT`-only `intent_readonly` Neon role and `allow_writes=False` in `MCPClientManager`). Creating, updating, or deleting employee/project/ticket records through chat is unsupported by design.
- **Per-message execution (no multi-turn server memory):** Each `POST /api/v1/agent/chat` call evaluates a self-contained query and returns an `AgentResult` plus `ExecutionTrace`; there is no persistent multi-turn server conversation state or cross-request memory store yet.
- **Heuristic + deterministic guardrails (LLM classifier off by default):** `GUARDRAILS_LLM_CLASSIFIER_ENABLED` defaults to `false` to preserve low latency and avoid consuming Gemini free-tier RPM quota. Prompt-injection detection relies on deterministic normalization and compiled pattern matching alongside strict untrusted-data framing and post-synthesis grounding checks.
- **Post-synthesis grounding heuristic overlap:** Grounding verification in [grounding.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/guardrails/grounding.py) compares key terms and identifiers against retrieved skill facts rather than running a second LLM fact-checking call.
- **Free-tier Gemini quota sensitivity & demo-only hosting:** With free-tier `gemini-3.5-flash-lite` and `gemini-embedding-001` keys, `LLM_OPERATION_LIMITER_ENABLED=true` (`12` gen RPM, `20` embed RPM, `LLM_RETRY_ON_RATE_LIMIT=false`, `LLM_MAX_RETRIES=1`) stops retry storms locally, but heavy concurrent demos can still encounter `HTTP 429` deterministic fallback or rejection. Render Free, Cloudflare Pages Free, and Neon Free also carry **no availability SLA** and cold-start sleep latency (~`60-90s` wake window).
- **Disabled integrations & synthetic data only:** CRM / External API MCP remains **disabled** (`api_server` is not spawned), and the entire knowledge corpus + database contain **synthetic demonstration data only** (no real employee, customer, or Lumiq records).

---

## 2. Demonstration-Mode Boundaries (Intentional for Stage 9D)

- **Synthetic company records and policies:** Database entities (`Rohit Sharma` / `EMP-101`, `John Carter` / `EMP-102`, `Ananya Rao` / `EMP-103`, projects `PRJ-201..204`) and policy documents ([Synthetic_Company_Leave_Policy.md](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/data/documents/Synthetic_Company_Leave_Policy.md), [Synthetic_Project_Allocation_Policy.md](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/data/documents/Synthetic_Project_Allocation_Policy.md)) contain **fictional demonstration data** rather than live company HR/PM records.
- **Pluggable identity without enterprise SSO:** `ExecutionContext` resolves permissions server-side from `AGENT_DEMO_PERMISSIONS` (`development`) or `AGENT_GRANTED_PERMISSIONS` via `get_request_execution_context`. Organizational SSO (OIDC/SAML/JWT/Neon Auth) is intentionally deferred behind the `ExecutionContextResolver` hook.
- **External CRM API disabled in live demo:** `MCP_API_ENABLED=false` and `SKILLS_DISABLED=["api"]` in [backend/.env.demo.example](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/.env.demo.example) because live company CRM credentials are unavailable. External CRM integration (`APISkill` + `api_server`) is verified through automated SSRF and loopback mock tests in `test_mcp_api_server.py` and `test_stage9c_e2e.py`.
- **Self-signed local Caddy CA & HTTP localhost compatibility:** Caddy serves `https://localhost:8443` with `tls internal` and omits HSTS on localhost so `http://localhost:5173` Vite development remains usable. Interactive browsers accept the localhost warning or trust Caddy's local root cert; headless browser automation without trusting the CA sees `ERR_CERT_AUTHORITY_INVALID`.

---

## 3. Non-Guarantees & Future Enterprise Roadmap (Stage 9E+)

- **Horizontal scaling:** Moving beyond single-container local Docker requires external rate limiting (e.g., API gateway or Redis) and distributing the read-only document corpus cleanly across replicas instead of a single host `:ro` bind mount.
- **Real enterprise authentication & RBAC:** Plug an organization-verified identity resolver (`ExecutionContextResolver`) mapping user roles/departments to scoped `granted_permissions` and row-level filters.
- **Public cloud HTTPS & ACME TLS:** Deploy behind real DNS with automated TLS certificates, `APP_ENV=production`, `HTTPS_ENFORCED=true`, strict `CORS_ORIGINS`, and reviewed subdomain HSTS (`HSTS_INCLUDE_SUBDOMAINS` kept `false` until verified).
- **Automated CI pipeline & centralized telemetry:** Add GitHub Actions workflows running backend/frontend suites on PRs and forward redacted JSON logs (`stdout`/`stderr`) to a centralized collector.
