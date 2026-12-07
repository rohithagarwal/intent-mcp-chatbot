# Public Demo Limitations & Enterprise Readiness Gap Analysis

> **Important Classification:** This deployment (`https://intent-mcp-chatbot.pages.dev` + `https://intent-mcp-chatbot-api.onrender.com`) is a **strictly ₹0 public demonstration system backed exclusively by synthetic data**. It is **not** configured or certified for enterprise production workloads.

---

## 1. Free-Tier Infrastructure Constraints

- **Render Free Web Service:**
  - Spins down after **`15 minutes`** of inactivity; cold starts take up to ~`60–90 seconds` (handled gracefully by the frontend's bounded cold-start retry flow, though the first user after sleep experiences delay).
  - Limited to **`512 MB` RAM**, **`0.1` shared CPU**, single Uvicorn worker (`--workers 1`), and **zero uptime SLA**.
- **Neon Free PostgreSQL (`fragrant-frog-32810403` / `demo-public`):**
  - Compute scales to zero after **`5 minutes`** of inactivity (~`1–3s` wake latency).
  - Subject to Free plan quotas: **`100` CU-hours/month**, **`1 GB` storage/project**, **`5 GB` public egress/month**, `10` branches/project, and `6-hour` history window.
  - **Protected Branches**, **IP Allowlists**, **disabling scale-to-zero**, and **SOC 2 / HIPAA** controls are unavailable on the Neon Free plan.
- **Cloudflare Pages Free & Turnstile:**
  - Static frontend hosting has no paid SLA; Turnstile (`mode: "managed"`) may challenge visitors behind shared proxies/VPNs or automated browsers.
- **Google Gemini Developer API (Free Tier):**
  - Authoritative project RPM/TPM/RPD quotas are enforced upstream by Google AI Studio and can change or throttle under concurrent usage.

---

## 2. Application & Quota Limitations

- **Ephemeral In-Process Limits (Single Instance):**
  - Per-IP (`10` RPM, burst `4`), global request (`3` RPM rolling, `100` UTC-day process cap), and `LLMService` operation limiters (`12` generation RPM, `20` embedding RPM with `LLM_RETRY_ON_RATE_LIMIT=false`) live solely in single-process RAM and reset whenever Render sleeps or restarts.
- **Trusted Proxy Caveat (`TRUSTED_PROXY_IPS=[]`):**
  - Leaving `TRUSTED_PROXY_IPS=[]` fails closed against `X-Forwarded-For` header spoofing, meaning all public visitors behind Render's ingress share the proxy peer bucket under `RATE_LIMIT_ENABLED`. Global `3` RPM limiting + Turnstile remain unaffected and active.
- **Stateless Transcript Design:**
  - Conversations are intentionally stateless per query on the server; history lives only in browser session memory and clears on refresh.
- **Fallback Synthesis:**
  - If Gemini hits `HTTP 429` or local `LLM_GENERATION_RPM=12` during synthesis, `SkillBasedAgent` returns a deterministic structured summary (`used_synthesis_fallback=True`) of retrieved records without inventing facts, though conversational prose quality degrades gracefully.

---

## 3. Data, Integration & Security Boundaries

- **Synthetic Data Only:** Both `demo-public` tables and bundled Markdown documents under `backend/data/documents` contain 100% synthetic demonstration records.
- **Disabled External API / CRM Integration:** `APISkill` (`api_server`) is disabled (`SKILLS_DISABLED=["api"]`, `MCP_API_ENABLED=false`).
- **No End-User Authentication / Multi-Tenant RBAC:** Public demo visitors share fixed read-only server permissions (`db:read`, `documents:read`, `business:execute`) protected against abuse via Turnstile and rate limits rather than per-user SSO login.
- **Public GitHub Visibility:** `https://github.com/rohithagarwal/intent-mcp-chatbot` is currently `PUBLIC` (audited with zero secrets across all committed files) to allow direct Render builds; private enterprise codebases should use restricted GitHub App permissions on a private repository.

---

## 4. Requirements Before Real Enterprise Production Use

Before deploying this architecture for real organizational data or users, all of the following are required:

1. **Identity & Authorization:** Replace demo permission defaults with OIDC/SSO JWT authentication and per-user/per-tenant RBAC mapped into `get_request_execution_context()`.
2. **Paid Managed Hosting & Always-On Compute:** Upgrade backend hosting (multi-worker containers, autoscaling, zero-sleep SLAs), Neon (Launch/Scale with Protected Branches, IP Allow/Private Networking, and audit retention), and paid Gemini API tiers.
3. **Distributed Rate Limiting & Observability:** Replace in-memory limiters and Turnstile replay caches with Redis / distributed store, add structured centralized log aggregation + metrics + alerting, and configure verified reverse-proxy CIDRs in `TRUSTED_PROXY_IPS`.
4. **Data Governance & Compliance:** Replace synthetic seed datasets via governed ETL, enable secret-manager rotation (`GEMINI_API_KEY`, DB credentials, tokens), and conduct formal penetration/red-team testing for tenant-specific prompt injection and PII policies.
