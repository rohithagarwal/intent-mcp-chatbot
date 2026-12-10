# Security & Guardrails Architecture

## Email Principal and Production Database Controls

Email draft ownership comes from the server-side `ExecutionContext.principal_id`; API request bodies cannot set it. In production/staging, email skill execution, email routes and report downloads require a verified authenticated principal. Draft CRUD, approval, cancellation, deletion, mock-delivery records and sent history are filtered to that principal. Artifact metadata is principal-bound and cross-principal lookup returns not-found. Audit entries record owner and actor principal.

The OIDC verifier permits RS256, ES256 and EdDSA keys from configured JWKS and requires signature, issuer, audience, expiry, issued-at and subject validation. Permissions are backend configuration; user-supplied permission claims are ignored. Provider-group-to-permission mapping is not implemented, so current configured email permissions are shared among authenticated users. Configure an appropriate common access policy before enabling multiple user roles.

The application-owned Neon role `email_app_role` has database access and read/write grants restricted to the `email_assistant` schema. It has no schema-create permission. The schema migration only adds a dedicated namespace, tables and indexes; it does not alter synthetic workplace tables or the MCP role. `EMAIL_DATABASE_URL` is stored in Render's secret environment with deployment disabled. The explicit production email flag remains off until identity and storage checks are complete. Actual email delivery remains mock-only.

Generated report artifacts remain in `SecureArtifactStore`, whose index and bytes are not durable across restart. Principal checks prevent cross-user reads while the process is alive, but production attachment continuity has not been verified. Do not enable production email until durable artifact storage is configured and tested.

The frontend supports an in-memory bearer-token callback but does not yet implement provider sign-in. Never persist tokens in browser local storage or trust a client-supplied principal.

> Consolidated security reference verified against source code across Phases 1–9.

---

## 1. Guardrails Inspection Points

```mermaid
flowchart TD
    In["HTTP Request Body (<= 32 KiB)"] --> G1["1. GuardrailsService.screen_input() (Unicode NFKC, Injection, Breakout, Secrets, PII)"]
    G1 -->|"Block"| OutBlock["Blocked Refusal (Zero LLM / Zero MCP)"]
    G1 -->|"Allow / PII Masked"| IntentLLM["IntentDetector (Gemini)"]
    IntentLLM --> Exec["SkillExecutor (Permission Gate + ContextVar)"]
    Exec --> MCP["MCP Tool Result"]
    MCP --> G2["2. inspect_step_result() (Summary, Data, Sources before InputBinding)"]
    G2 -->|"Block"| SkipDep["Step Blocked -> Dependent Steps Skipped"]
    G2 -->|"Sanitized"| NextStep["Next DAG Step (e.g. BusinessSkill)"]
    NextStep --> G3["3. inspect_retrieved_bundle() (Combined Payload <= 24,000 chars + Trace Sources)"]
    G3 -->|"Block"| OutBlock2["Blocked Refusal (sources=[])"]
    G3 -->|"Allow"| Synth["Gemini Synthesis (untrusted_retrieved_data delimiter)"]
    Synth --> G4["4. validate_output() / OutputGrounder (IDs, CHK-* Citations, Fallback, PII/Secrets)"]
    G4 --> SafeResp["Sanitized AgentChatResponse + Redacted JSON Logs"]
```

---

## 2. Implemented Controls by Layer

### 2.1 Edge, Proxy & Transport Hardening
- **Request-Size Limits:** [Caddyfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/caddy/Caddyfile) enforces `request_body { max_size 32KB }` (`32,000` bytes) on backend routes; [middleware.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/middleware.py) enforces `StreamingBodyLimitMiddleware` (`MAX_REQUEST_BODY_BYTES=32768`) inspecting both `Content-Length` headers and streamed chunk totals (`HTTP 413`).
- **Trusted Proxy & HSTS Safety:** Reverse proxy overwrites `X-Forwarded-Proto`, `X-Forwarded-For`, and `X-Real-IP`. FastAPI checks `TRUSTED_PROXY_IPS` (`["172.28.0.0/24"]` in Compose) via `_is_trusted_https_request()` consistently across both `RequestContextAndSecurityMiddleware` and `global_server_error_handler` — never blindly trusting client-spoofed `X-Forwarded-Proto`. HSTS is omitted on `localhost` and `includeSubDomains` requires explicit validation.
- **HTTP Security Headers & CORS:** API routes emit `X-Request-ID`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy: camera=(), microphone=(), geolocation=()`, `Cache-Control: no-store`, and `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`. Caddy serves static SPA assets with strict `default-src 'self'` CSP. `CORSMiddleware` permits explicit configured origins only (wildcard `*` rejected when `APP_ENV=production`).

### 2.2 Container & Runtime Secret Isolation
- **Non-Root Containers:** [backend/Dockerfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/Dockerfile) runs as `appuser` (`UID/GID 10001`) with `a-w` code permissions; [frontend/Dockerfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/Dockerfile) runs as `nginx` (`UID 101`). Both run with `no-new-privileges:true` and `cap_drop: [ALL]` in [deploy/compose.yml](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/compose.yml).
- **Internal Networking:** `backend` and `frontend` expose ports strictly on `chatbot_internal` (`172.28.0.0/24`); only Caddy publishes host ports, bound to `127.0.0.1` for local deployment.
- **Runtime Secret Management:** Secrets use Pydantic `SecretStr` (`gemini_api_key`, `mcp_database_url`, `neon_admin_database_url`, `mcp_api_auth_token`). `.dockerignore` and `.gitignore` exclude `.env` and `.env.*` (except safe `.env.example` / `.env.demo.example`). `frontend/dist` contains zero secrets.
- **Administrative DSN Isolation:** `NEON_ADMIN_DATABASE_URL` is strictly for offline CLI/schema scripts (`provision_neon_db.py`, `ingest_documents.py`), omitted from runtime containers, excluded from `MCPServerConfig.env`, and actively rejected at startup if present in `database_server` or `document_server`.

### 2.3 Input, Retrieval & Output Guardrails ([backend/app/guardrails/](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/guardrails))
- **Prompt Injection & Input Screening ([patterns.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/guardrails/patterns.py)):** Applies Unicode NFKC normalization and strips zero-width/bidi obfuscation chars (`_OBFUSCATION_CHARS_RE`). Deterministically blocks tag breakouts (`</user_query>`, `</untrusted_retrieved_data>`, `<|system|>`), privilege escalations (`db:write`, `NEON_ADMIN_DATABASE_URL`, `bypass guardrails`), exfiltration directives, jailbreak personas (`DAN`), and imperative overrides while permitting analytical/quoted educational questions.
- **Retrieved-Content Sanitization & Pre-Embedding Gate ([grounding.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/guardrails/grounding.py)):** `inspect_step_result()` scans summaries, data, and source strings *before* `StepInputBinding` (`BusinessSkill`), and `inspect_retrieved_bundle()` caps combined payload size (`guardrails_max_retrieved_chars_total=24000`). `sanitize_embedding_inputs()` blocks secrets and masks PII prior to Gemini embedding `count_tokens` (`<= 2000`) calls.
- **Secret Scanning & Log Redaction ([secrets.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/guardrails/secrets.py), [logging.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/utils/logging.py)):** Combines structural regexes (PEM keys, `AIza...`, `sk-`, `ghp_`, JWTs, `postgresql://<user>:<password>@`, `Bearer`, sensitive key assignments) with ephemeral HMAC-SHA256 digests + sliding `>= 10`-char fragment checks (never storing plaintext secrets in guardrail state). `StructuredJsonFormatter` uses bounded serialization and scrubs secrets/PII across stdout backend logs, stderr MCP subprocess logs (keeping stdout strictly for JSON-RPC), tracebacks, and HTTP `500`/`502`/`503` responses.
- **Supported PII Patterns ([pii.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/guardrails/pii.py)):** Masks US SSNs (`_SSN_RE`), Luhn-validated 13–19 digit payment cards (`_passes_luhn`), phone numbers (`_PHONE_RE`), external emails (`_EMAIL_RE`), and salary key/text assignments (`_SALARY_TEXT_RE` / `_SALARY_FIELD_KEYS`), while keeping domain IDs (`EMP-*`, `PRJ-*`, `TSK-*`, `CUST-*`, `ACT-*`) and allowing `@synthetic-demo.local` only when `is_synthetic_context=True` in non-production environments.
- **Output Grounding:** `OutputGrounder` enforces domain ID grounding, rejects fabricated `CHK-*` citations, filenames, or cross-record section/page mix-and-match, prevents overclaiming on partial failures, and blocks `<untrusted_retrieved_data>` / instruction marker leaks — falling back deterministically on violations.

### 2.4 MCP, Database, API & Filesystem Boundaries
- **Permission & Allowlist Architecture:** `AgentChatRequest` (`extra="forbid"`) and `get_request_execution_context()` prevent client-supplied permissions. `SkillExecutor` checks `skill.required_permissions <= context.granted_permissions`, and `MCPToolAllowlist` validates explicit `(server_name, tool_name)` pairs with `allow_writes=False`.
- **Database Safety ([database_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/database_server.py), [vector_store.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/retrieval/vector_store.py)):** Connects using `SELECT`-only `intent_readonly` over Neon `-pooler` (`sslmode=require`, `prepare_threshold=None`), executes only fixed parameterized `SELECT` queries inside `SET TRANSACTION READ ONLY` with transaction-local `statement_timeout`, bounds rows (`mcp_db_max_rows=50`), and isolates synthetic rows (`is_synthetic`).
- **SSRF Protection ([api_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/api_server.py)):** Restricts `api_server` to a single HTTPS hostname/path allowlist (no wildcards, IP literals, userinfo, or HTTP), blocks 3xx redirects, bounds streamed bytes (`131,072`), and pins single-lookup DNS results in `SSRFSafeAsyncTransport` (rejecting private, loopback, link-local, metadata `169.254.169.254` / `fd00:ec2::254`, CGNAT, multicast, reserved, and mapped IPv6 addresses).
- **Document Sandbox & Parser Limits ([document_server.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/mcp/servers/document_server.py), [extractors.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/retrieval/extractors.py)):** Compose mounts `MCP_DOCS_ROOT_DIR` read-only (`:ro`). `document_server` rejects path traversal, symlinks/reparse points across every parent segment, opens with `O_NOFOLLOW`/`fstat` verification, and parser checks reject encrypted/malformed/zero-text PDFs, `.docx` macros (`vbaProject.bin`), XXE (`<!DOCTYPE`/`<!ENTITY`), ZIP traversal, and ZIP compression bombs.
- **Availability & Quota Controls:** Turnstile bot verification (`403` before quota spend), per-IP rolling limiters, `GlobalQuotaLimiter` (`3` accepted requests / rolling `60s`, `100` / UTC-day best-effort process budget), independent `LLMService` operation limiters (`12` generation RPM / `20` embedding RPM with `LLM_RETRY_ON_RATE_LIMIT=false` and `LLM_MAX_RETRIES=1`), per-route semaphores (`8` agent / `16` intent), LLM semaphore (`3` in Render prod / `12` local), MCP queue limit (`32`), request deadlines (`120s` / `45s`), and clean actor cancellation protect against resource exhaustion.
- **Hardened Surface:** In `APP_ENV=production`, `GET /health` remains minimal (`ok`/`starting`), `GET /health/ready` requires constant-time `READINESS_DIAGNOSTIC_TOKEN` (`HTTP 404` otherwise, zero internal MCP/DB leakage), Swagger/OpenAPI docs, `/api/v1/llm/test`, and `/api/v1/intent/detect` (`EXPOSE_INTENT_DETECT_IN_PRODUCTION=false`) are disabled, and CRM/API MCP stays disabled.
- **Secure Report Artifact Storage & Download ([reports/storage.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/storage.py), [api/reports.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/api/reports.py)):** Generated report files are stored server-side outside web roots using non-guessable `rep_<token>` identifiers (`ARTIFACT_ID_RE`), gated by `reports:generate` on both execution and `GET /api/v1/reports/{artifact_id}/download`, bounded by size (`max_artifact_bytes=15_000_000` default / `REPORTS_MAX_ARTIFACTS=200` / `REPORTS_TTL_SECONDS=3600`), checked against `O_NOFOLLOW` / symlink traversal / SHA-256 checksum drift, sanitized against poisoned retrieval instructions and disallowed PII before rendering, and served with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and `X-Artifact-SHA256`. Database access remains strictly read-only (`intent_readonly`).

---

## 3. Explicit Security Limitations & Non-Guarantees

- **Not Completely Immune to Prompt Injection or Hallucination:** Deterministic rules, `<untrusted_retrieved_data>` delimiters, and `OutputGrounder` substantially reduce risk, but no LLM system can guarantee 100% immunity against novel semantic/multi-turn adversarial phrasing or subtle narrative inaccuracies that do not alter entity IDs or citation strings.
- **Identity Provider Not Configured:** The backend now verifies OIDC JWTs when issuer, audience and JWKS settings are supplied. No provider or frontend sign-in flow is configured, so production email stays disabled. Permission mapping is currently uniform server configuration rather than provider-group RBAC.
- **Fragmented / Obfuscated Secrets:** `SecretScanner` catches structured patterns and `>= 10`-char configured fragments, but intentionally does not attempt to reassemble arbitrary `< 8`-char pieces split across separate JSON fields or decode Base64/hex payloads lacking credential prefixes to avoid false positives on benign data.
- **PII Pattern Scope:** Deterministic regex masking covers US-formatted SSNs, Luhn payment cards, standard North American/international phone patterns, email addresses, and explicit salary labels — it does not perform general NER for unstructured names, non-US tax IDs, or free-form addresses.
- **Single-Instance In-Memory Limits (No Distributed State):** Per-IP, global (`3` RPM / `100` UTC day), and `LLMService` (`12` gen RPM / `20` embed RPM) counters live strictly in process memory for a single `--workers 1` instance and reset on Render Free sleep or restart. Authoritative provider quotas must still be monitored in Google AI Studio.
# Email API security boundary

The Email Assistant security boundary now includes principal ownership, a restricted Neon application role, and optional private Neon Object Storage. The account has a private `email-report-artifacts` bucket and branch-scoped storage credential; Render secret variables are staged without deployment. Production email remains explicitly disabled until OIDC is selected and deployed database/object-storage behavior is verified.

Email draft, approval and send endpoints require separate server-derived permissions. Send checks the approval digest over the exact current draft contents, edits return to draft state, and all delivery is mock-only. SQLite and PostgreSQL stores persist state transitions and audit events. Draft CRUD, approval, mock delivery, sent history and audit access are owner-scoped; principal identifiers are omitted from public email responses.

The agent-side email skill additionally requires `db:read` and `email:draft`. Recipient and project facts come from exact shared synthetic-data records. Report attachment creation/edit/approval/send rechecks `reports:generate`, opaque artifact access, owner, format and size. The artifact store can persist bytes and owner metadata to private S3-compatible storage; its fake-S3 restart tests pass, but the configured live bucket has not yet been exercised by the application.

The frontend does not accept permission claims or principal IDs. It can attach a token provided by the selected identity SDK in memory; the provider-specific sign-in/callback flow remains unimplemented. Group/role permission mapping is also missing. Keep production email disabled until those identity decisions and live restart/ownership checks pass.
