# 21 — Known Limitations and Future Improvements

> **Important Classification:** This public deployment (`https://intent-mcp-chatbot.pages.dev`) is a **strictly ₹0 demonstration system using 100% synthetic data** — NOT an enterprise production platform.

---

## 1. Current Technical & Free-Tier Limitations

### Infrastructure & Quotas
- **Render Free Sleep & Sizing:** Spins down after `15` minutes of inactivity (`~60–90s` cold start handled by React's `loadMetadataAttempt` retry loop), capped at `512 MB` RAM, `0.1` CPU, `--workers 1`, and zero uptime SLA.
- **Neon Free (`demo-public`):** Compute suspends after `5` minutes idle (`~1–3s` wake); capped at `100` CU-hours/month, `1 GB` storage, `5 GB` egress, and lacks Protected Branches / IP Allowlists / SOC 2 controls.
- **In-Memory Limiters & Cache:** `InMemoryRateLimiter`, `GlobalQuotaLimiter` (`3` RPM rolling / `100` UTC-day best-effort cap), `TurnstileVerifier` replay cache (`5000` digests / `300s`), and `LLMService` operation limiters (`12` gen / `20` embed RPM) live strictly in process RAM and reset on container sleep or restart.
- **`TRUSTED_PROXY_IPS=[]` on Render:** Leaving `TRUSTED_PROXY_IPS=[]` prevents `X-Forwarded-For` spoofing, at the tradeoff that visitors share Render's proxy peer bucket under per-IP limiting while still gated by Turnstile + `GlobalQuotaLimiter`.

### Functional & Security Scope Boundaries
- **Synthetic Data Only:** Both Neon `demo-public` and `backend/data/documents` contain exclusively synthetic records (`is_synthetic = true`).
- **External CRM Disabled:** `APISkill` and `api_server` remain disabled (`MCP_API_ENABLED=false`, `SKILLS_DISABLED=["api"]`); live `SSRFSafeAsyncTransport` behavior is covered by backend tests using `MockTransport`, not an external SaaS CRM.
- **No End-User Login / Per-User RBAC:** All demo queries share server-configured permissions (`db:read`, `documents:read`, `business:execute`).
- **Stateless API:** Conversations are independent per query (`AgentChatRequest` takes only `{"query"}`).
- **Probabilistic Guardrail & Regex Boundaries:** No LLM pipeline has 100% mathematical immunity against novel semantic jailbreaks; `SecretScanner` catches structured patterns and `>= 10`-char configured fragments without attempting to decode arbitrary Base64 or `< 8`-char fragmented text, and `PIIRedactor` matches regex-structured SSNs/Luhn cards/phones/emails/salaries rather than general NER names or addresses.

---

## 2. Clean Extension Points Already Built into the Codebase

The codebase intentionally exposes pluggable seams so enterprise upgrades do not require rewriting core orchestration:

| Feature to Upgrade | Existing Seam in This Repo | How to Upgrade Cleanly |
|---|---|---|
| **Organizational SSO / Multi-Tenant RBAC** | `app.state.execution_context_resolver` in [`dependencies.py:L44-61`](../../backend/app/api/dependencies.py#L44-L61) | Register an async OIDC/JWT resolver verifying tokens and mapping user roles into `ExecutionContext.granted_permissions`. |
| **Add a New Read-Only Domain Skill** | `BaseSkill` + `SkillRegistry` in [`skills/`](../../backend/app/skills) | Add `IntentName`, update `INTENT_CATALOG`, implement `BaseSkill` subclass + provider protocol + MCP allowlist entry, and register in `build_default_skill_registry()`. |
| **Swap or Add an LLM Provider** | `BaseLLMProvider` + `register_llm_provider()` in [`llm/factory.py`](../../backend/app/llm/factory.py) | Implement `BaseLLMProvider` (e.g., Vertex AI / OpenAI / Anthropic adapter) and set `LLM_PROVIDER`. |
| **Distributed Rate Limiting & Multi-Replica Scale** | `InMemoryRateLimiter` & `GlobalQuotaLimiter` in [`abuse_protection.py`](../../backend/app/api/abuse_protection.py) | Replace in-memory deques/buckets with Redis Lua atomic limiters + set verified load-balancer CIDRs in `TRUSTED_PROXY_IPS`. |
| **Enterprise Document Corpus** | `scripts/ingest_documents.py` + `ReadOnlyDocumentVectorRepository` | Run `--real` partition ingestion against governed S3/read-only mounted PDFs/DOCX/MD corpus (with optional cross-encoder reranking). |

For the operational sign-off limitation summary, see [`docs/production-limitations.md`](../production-limitations.md).

**Next:** [22 — Mentor Interview Preparation](22-mentor-interview-preparation.md)
