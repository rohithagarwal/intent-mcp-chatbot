# 22 — Mentor Interview Preparation

> **Goal:** Defend every architectural, security, MCP, RAG, and deployment decision clearly to your mentor using real module names, numbers, and live evidence from this repository.

---

## 1. Two-Minute Architecture Pitch (Memorize This Flow)

> *"I built an **Intent-Based AI Chatbot with MCP** using FastAPI, React + TypeScript + Zod, Google Gemini (`gemini-3.5-flash-lite` + `gemini-embedding-001`), and Neon PostgreSQL + `pgvector`. Rather than giving an unconstrained ReAct agent direct database credentials, I separated language tasks from deterministic control flow: `GuardrailsService` screens user input first, `IntentDetector` extracts a structured `IntentName` + entities at temperature `0.0`, deterministic `SkillSelector` + `validate_and_order_execution_plan` builds a DAG of skills, `SkillExecutor` checks deny-by-default permissions per step, and isolated stdio MCP subprocesses (`database_server`, `document_server`, optional `api_server`) execute strictly allowlisted read-only operations against an `intent_readonly` Neon role inside `SET TRANSACTION READ ONLY`. Finally, `OutputGrounder` verifies every domain ID and `CHK-*` citation before returning the response—with deterministic synthesis fallback if Gemini ever fails or hallucinates."*

---

## 2. Hard Follow-Up Questions & Crisp Answers

### Q1. "Why didn't you just use LangGraph or LangChain?"
**Answer:** Enterprise internal support tools need bounded latency, strict RBAC, and exact audit trails. In [`backend/app/agent/`](../../backend/app/agent), `SkillSelector` + `validate_and_order_execution_plan()` + `SkillExecutor` give us deterministic DAG execution in ~700 lines of async Python with zero probabilistic tool-choice loops, per-step `ContextVar` permission enforcement, inter-step `RetrievalSanitizer` checkpoints before `StepInputBinding`, and direct 1:1 serialization into React's strict `ExecutionTraceSchema`.

### Q2. "What stops Gemini from running `DROP TABLE` or reading tables it shouldn't?"
**Answer:** Five independent layers enforce read-only isolation:
1. **No raw SQL generation:** `IntentDetector` outputs an enum (`IntentName`) and filter values (`IntentEntities`)—never SQL.
2. **Permission gates twice:** `SkillExecutor` checks `skill.required_permissions <= context.granted_permissions`, and `MCPToolAllowlist` (`policy.py`) checks exact `(server_name, tool_name)` pairs with `allow_writes=False`.
3. **Parameterized fixed `SELECT`s:** `database_server.py` executes only pre-written parameterized `SELECT` queries (`_run_readonly_select` asserts `SELECT ` prefix, caps `<= 50` rows, `5000ms` timeout).
4. **PostgreSQL transaction mode:** Every query opens inside **`SET TRANSACTION READ ONLY`**, verified to raise `ReadOnlySqlTransaction` on `INSERT`/`DELETE`/`TRUNCATE`.
5. **Dual-role Neon credentials:** Runtime uses strictly `MCP_DATABASE_URL` (`intent_readonly`, `SELECT`-only grants on 6 tables). `database_server` and `document_server` actively refuse to boot if `NEON_ADMIN_DATABASE_URL` appears in their environment.

### Q3. "How did you avoid AnyIO cancel-scope crashes with concurrent MCP calls?"
**Answer:** In [`backend/app/mcp/client.py`](../../backend/app/mcp/client.py), every MCP server subprocess is owned by a single long-lived **`_MCPServerActor`** asyncio task running `_run_loop()`. HTTP request tasks never enter or exit AnyIO `Client` cancel scopes directly; instead they enqueue `_CallCommand` futures on a bounded `asyncio.Queue` (`maxsize = max_pending_calls + 8`). That +8 headroom ensures `_StopCommand`, `_CheckPoolCommand`, and `_ReconnectCommand` never stall behind saturated traffic, while excess calls fast-fail with `MCPBackpressureError` (`HTTP 503` + `Retry-After: 2`).

### Q4. "How do you stop prompt injection—both directly from users and hidden inside documents?"
**Answer:**
- **Direct input (`GuardrailsService.screen_input` in `patterns.py` & `secrets.py`):** Applies Unicode NFKC normalization, strips zero-width/bidi characters, blocks tag breakouts (`</user_query>`, `<|system|>`), privilege escalations (`db:write`, `bypass guardrails`), secret leaks, and imperative overrides/jailbreaks—while allowing innocent quoted educational questions (`advisory_meta_mention=True`).
- **Indirect / Retrieved data (`RetrievalSanitizer` + `untrusted_retrieved_data`):** `inspect_step_result()` neutralizes directives in fetched chunks *before* `BusinessSkill` consumes them via `StepInputBinding`; `inspect_retrieved_bundle()` caps payloads at `24,000` chars; synthesis wraps JSON inside `<untrusted_retrieved_data>` delimiters; and `OutputGrounder` audits `EMP-*`/`PRJ-*`/`CHK-*`/filename/section-page consistency afterward.

### Q5. "How do you prevent secret leaks in logs or responses?"
**Answer:** Three places:
1. `SecretFingerprinter` ([`secrets.py`](../../backend/app/guardrails/secrets.py)) hashes configured `SecretStr` secrets at boot using a per-process 32-byte `os.urandom(32)` ephemeral HMAC-SHA256 key (full secret + 8-char edges + 10-char sliding windows) — **never keeping plaintext secrets in guardrail memory**.
2. `StructuredJsonFormatter` + `set_log_redactors()` ([`logging.py`](../../backend/app/utils/logging.py)) scrub logs, tracebacks, and MCP stderr recursively (preserving safe integer keys like `total_tokens`), while `api_server` and `database_server` scrub error details before returning.
3. Docker builds exclude `.env*`, non-root `appuser` owns read-only `backend/app`, and React's bundle holds zero backend secrets (`VITE_API_BASE_URL` only).

### Q6. "How does hybrid document search work, and how are PDF/DOCX attacks stopped?"
**Answer:** `document_server` (`asearch_documents`) blends `pgvector` HNSW cosine similarity (`gemini-embedding-001`, `1536`-dim L2-normalized, `0.70` weight) with PostgreSQL `to_tsvector('simple', ...)` + escaped `ILIKE` (`0.30` weight) and `:ro` local disk lexical scoring. On disk, `document_server.py` verifies every path segment against symlinks/reparse points and uses `O_NOFOLLOW` + `os.fstat`/`os.lstat` inode checks against TOCTOU swaps. `extractors.py` blocks encrypted/over-page/zero-text PDFs and rejects DOCX macros (`vbaProject.bin`), XXE (`<!DOCTYPE`/`<!ENTITY`), ZIP traversal, and `>50:1` compression-ratio ZIP bombs.

### Q7. "What happens if Gemini returns a `429` rate limit or hallucinates an ID during the live demo?"
**Answer:** After retrieval completes, if `LLMService` raises an error OR `OutputGrounder.validate_output()` catches an ungrounded `PRJ-999` / fake `CHK-*` / prompt leak / overclaimed partial failure, `SkillBasedAgent` seamlessly runs `_build_deterministic_fallback()` ([`orchestrator.py`](../../backend/app/agent/orchestrator.py)), marks `used_synthesis_fallback=True`, and still delivers verified database/document facts with zero hallucination.

### Q8. "What are the honest gaps keeping this from enterprise production?"
**Answer:** Four clear items tracked in [`21-known-limitations-and-future-improvements.md`](21-known-limitations-and-future-improvements.md): (1) replace shared server demo permissions with OIDC/SSO JWT mapped into `app.state.execution_context_resolver`; (2) move per-IP, global `3` RPM, and Turnstile caches from single-process RAM to Redis + set verified reverse-proxy CIDRs in `TRUSTED_PROXY_IPS`; (3) upgrade off Render Free/Neon Free (`15m`/`5m` sleep, `512 MB` RAM, no SLA) onto always-on paid tiers with Neon Protected Branches; and (4) connect governed enterprise data + re-enable CRM MCP (`MCP_API_ENABLED=true`).

---

## 3. Mentor Demo Walkthrough Reference

Follow the curated 7-step script and exact test queries in [`docs/mentor-demo-guide.md`](../mentor-demo-guide.md) (and [`docs/mentor_demo.md`](../mentor_demo.md) for local Docker `:8443`). Remember to space live public queries by **~20 seconds** unless demonstrating the `3` RPM global rate limiter at the end!

**Next:** [23 — Glossary](23-glossary.md)
