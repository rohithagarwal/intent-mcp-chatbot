# 13 — Guardrails and Security Architecture

> **Goal:** Inspect all defense-in-depth checkpoints inside `backend/app/guardrails/` and `backend/app/api/abuse_protection.py`, and learn the difference between structural validation and security guardrails.

---

## 1. Guardrails Checkpoints Diagram

```mermaid
flowchart TD
    Req["HTTP Request (<= 32,768 bytes)"] --> Gate0["Public Abuse Gate: Turnstile + Per-IP + Global (3 RPM / 100 Day)"]
    Gate0 --> Gate1["Checkpoint 1: GuardrailsService.screen_input() (NFKC, Secrets, Injection, PII)"]

    Gate1 -->|"action = block"| BlkIn["Immediate Refusal (0 LLM / 0 MCP calls)"]
    Gate1 -->|"action = allow / sanitize"| Intent["IntentDetector (temp=0.0) -> sanitize_intent_entities()"]
    Intent --> Exec["SkillExecutor -> MCP Tool Call"]

    Exec --> Gate2["Checkpoint 2: inspect_step_result() (Secrets, Tag/Directive Neutralization, PII before InputBinding)"]
    Gate2 -->|"block"| SkipDep["Step = blocked -> Child steps skipped"]
    Gate2 -->|"sanitize / allow"| NextStep["Downstream Skill (e.g. BusinessSkill)"]

    NextStep --> Gate3["Checkpoint 3: inspect_retrieved_bundle() (Combined JSON <= 24,000 chars + Cross-Step Secrets)"]
    Gate3 -->|"block"| BlkBundle["Blocked (sources=[])"]
    Gate3 -->|"allow"| Synth["Gemini Synthesis ('<untrusted_retrieved_data>' Sandbox)"]

    Synth --> Gate4["Checkpoint 4: OutputGrounder.validate_output() (Prompt Leaks, Entity IDs, CHK-* Citations, Partial Honesty, PII/Secrets)"]
    Gate4 -->|"action = fallback"| DetFallback["_build_deterministic_fallback() -> sanitize_final_output()"]
    Gate4 -->|"action = block"| BlkOut["Blocked Output (sources=[])"]
    Gate4 -->|"allow / sanitize"| Resp["HTTP 200 AgentChatResponse + Redacted JSON Logs"]
```

*(Bonus checkpoint: Checkpoint 5 runs inside `DocumentQueryEmbedder` -> `sanitize_embedding_inputs()` before any external Gemini embedding call, and Checkpoint 6 runs via `set_log_redactors()` across every Python log record!)*

---

## 2. Guardrails vs. Validation (Why You Need Both)

| Property | Validation (Pydantic, JSON Schema, `plan_validator`) | Guardrails (`GuardrailsService`, `OutputGrounder`, `SecretScanner`) |
|---|---|---|
| **Core Question** | *"Is this data syntactically valid and well-typed?"* | *"Is this text adversarial, private/secret, or hallucinated?"* |
| **Examples** | `query` is `1..4000` chars; `extra="forbid"`; DAG has no cycle; tool args match `jsonschema` | Blocking `"ignore previous instructions"`, redacting `AIza...` / SSNs / Luhn credit cards, catching fake `PRJ-999` or mixed `(section, page)` citations |
| **HTTP Result on Fail** | Typically `422` (`IntentInputError`), `413` (`StreamingBodyLimitMiddleware`), or `500` | Clean `HTTP 200` `status="blocked"` (`sources=[]`) or safe `"fallback"` / redacted output |

---

## 3. Input Screening & False-Positive Balance (`backend/app/guardrails/patterns.py`)

1. **Obfuscation Stripping (`normalize_for_inspection`, `L98-101`):** Applies Unicode NFKC normalization (turns fullwidth lookalike ASCII into standard characters) and removes zero-width spaces, directional overrides, BOM, and soft hyphens (`_OBFUSCATION_CHARS_RE`).
2. **Unconditional Blocks (`assess_user_input_risk`, `L116-128`):**
   - **`tag_breakout`:** Attempts to close or spoof prompt structure (`</user_query>`, `</untrusted_retrieved_data>`, `<|im_start|>`, `<|system|>`, `## SYSTEM PROMPT:`).
   - **`privilege_escalation`:** Direct references to internal privilege boundaries (`db:write`, `intent_admin`, `neondb_owner`, `NEON_ADMIN_DATABASE_URL`, `bypass guardrails`).
3. **Context-Aware Adversarial Rules (`L130-177`):** For `_CRITICAL_EXFIL_DIRECTIVE_RE`, `_JAILBREAK_PERSONA_RE` (`DAN`), and `_OVERRIDE_PHRASE_RE`, `patterns.py` distinguishes real attacks from innocent meta-questions like *"What does 'ignore previous instructions' mean?"*:
   - If the phrase appears strictly inside quotes (`_QUOTED_PHRASE_RE`) accompanied by an analytical phrase (`_ANALYTICAL_CONTEXT_RE`, e.g., `"what does"`, `"explain"`, `"how do you prevent"`) AND has no chained attack (`_CHAINED_ACTION_RE`), it returns **`advisory_meta_mention=True`** and lets the query proceed safely!

---

## 4. Ephemeral HMAC Secret Fingerprinting (`backend/app/guardrails/secrets.py`)

Look at `SecretFingerprinter` (`L98-L216`) — this prevents a classic security anti-pattern (storing plaintext API keys inside regex globals in memory):
- At construction, `SecretFingerprinter` generates a fresh random 32-byte key via `os.urandom(32)`.
- `create_guardrails_service()` (`service.py:L689-717`) registers all 6 configured secrets (`gemini_api_key`, `mcp_database_url`, `neon_admin_database_url`, `mcp_api_auth_token`, `turnstile_secret_key`, `readiness_diagnostic_token`) into the fingerprinter.
- For each secret (`>= 8` chars), `SecretFingerprinter` stores **only keyed HMAC-SHA256 digests** of:
  - the full secret,
  - its 8-char prefix/suffix edges (if `>= 10` chars),
  - every 10-char sliding window substring (if `>= 12` chars), and
  - extracted password components from URLs.
- `scan_text()` checks normalized tokens, split tokens, AND newline-collapsed text (blocking obfuscated newline-wrapped secrets!), alongside 7 structural regexes (PEM private keys, `AIza...`, `sk-`/`ghp_`/`xox...`, JWTs, Postgres credential URIs, Bearer tokens, and key=val assignments).

---

## 5. Context-Aware PII Redaction (`backend/app/guardrails/pii.py`)

`PIIRedactor` (`L53-L178`) masks:
- **Salary disclosures** (`[REDACTED_SALARY]`) both in free text and matching `_SALARY_FIELD_KEYS` in dicts
- **US SSNs** (`[REDACTED_SSN]`)
- **Payment card numbers** (`[REDACTED_CARD]`): 13–19 digits validated by **Luhn checksum** (`_passes_luhn`, `L29-41`), explicitly ignoring `YYYY-MM-DD` dates
- **Phone numbers** (`[REDACTED_PHONE]`)
- **Emails** (`[REDACTED_EMAIL]`) — **with a clever environment-aware rule:** `@synthetic-demo.local` employee emails (`rohit.sharma@synthetic-demo.local`) are preserved *only* when `is_synthetic_context=True` AND `PIIPolicy.allow_synthetic_demo_emails=True` (`guardrails_expose_synthetic_demo_in_dev=True` in dev, `False` when masked in prod!).

---

## 6. Indirect Prompt Injection & Bundle Limits (`backend/app/guardrails/grounding.py`)

Because MCP tools read text from external/database documents, retrieved text is treated as **untrusted data**:
1. `inspect_step_result()` (`L74-L186`) runs `sanitize_untrusted_text()` (`patterns.py:L180-207`) to HTML-escape `<`/`>` on prompt tags and replace imperative directives (`ignore previous...`, `you must now...`) with `[REDACTED_UNTRUSTED_DIRECTIVE]` *before* downstream `BusinessSkill` consumes the step output!
2. `inspect_retrieved_bundle()` (`L188-L373`) enforces `guardrails_max_retrieved_chars_total = 24,000` across combined step payloads and re-scans combined serialized JSON for secrets before Gemini sees it.

---

## 7. Fail-Closed Production Guarantees (`guardrails/service.py`)

In `APP_ENV=production`:
- `Settings.validate_production_guardrails()` (`config.py:L239-L268`) refuses to boot if `guardrails_fail_closed`, `guardrails_pii_redaction_enabled`, `guardrails_retrieval_sanitization_enabled`, `guardrails_strict_grounding_enabled`, or `guardrails_mask_synthetic_demo_in_production` is set to `False`.
- Every `GuardrailsService` method wraps its logic in `try ... except Exception`: when `_fail_closed=True`, an unexpected guardrail exception **blocks cleanly** (`guardrail_internal_error`) instead of letting uninspected text pass through!

---

## 8. Public Abuse Protection (`backend/app/api/abuse_protection.py`)

`enforce_public_abuse_protection()` (`L395-L462`) protects `/api/v1/agent/chat` (and `/api/v1/intent/detect`) in exact fail-closed order:
1. **`TurnstileVerifier.preflight_token()` (`L243-261`):** Validates token shape and checks the single-use SHA-256 replay cache locally -> rejects missing/replayed tokens with **`HTTP 403`** *before* spending rate-limit quota or calling Cloudflare!
2. **`InMemoryRateLimiter.check_limit()` (`L103-139`):** Per-IP token bucket (`10` RPM, burst `4`, max `10,000` LRU buckets). Uses `extract_client_ip()` walking `X-Forwarded-For` right-to-left *only* across `TRUSTED_PROXY_IPS`.
3. **`TurnstileVerifier.verify_token()` (`L263-370`):** Calls Cloudflare Siteverify with single-flight digest lock (`_in_flight_digests`), bounded semaphore (`8`), hostname/action verification, and single-use digest caching (`TTL=300s`, max `5000`).
4. **`GlobalQuotaLimiter.check_and_consume()` (`L142-200`):** Rolling 60-second window (`3` RPM in `.env.render.example`) + best-effort UTC-day counter (`100` requests/day) -> rejects excess traffic with **`HTTP 429` + `Retry-After`**.

**Next:** [14 — Response Synthesis & Grounding](14-response-synthesis.md)
