# Testing Documentation

> Maintained incrementally across phases.

## Unit & API Tests (No Paid API Calls)

Run from `backend/`:

```powershell
pytest -v
```

`pytest.ini` configures `addopts = -m "not integration"`, so live integration tests are excluded from default runs.

### Phase 1 Coverage (`tests/test_health.py`)
- `GET /health` response schema, status, and `X-Request-ID` header
- Safe vs. malformed `X-Request-ID` handling
- Swagger UI (`/docs`) and OpenAPI (`/openapi.json`) availability
- `Settings` validation failures on invalid values
- Log redaction of sensitive keys while preserving numeric token usage telemetry

### Phase 2 Coverage (`tests/test_llm_service.py`, `tests/test_llm_api.py`)
- `SecretStr` protection and blank-secret normalization
- Extensible provider factory & configuration validation
- `GeminiProvider` initialization (`vertexai=False`, millisecond timeout), message/system mapping, structured config, `aclose()`, and SDK/transport error translation
- `LLMService` bounded retries with exponential backoff + jitter on transient failures (`429`, timeouts, `503`/`504`) and zero retries on auth/schema errors
- Local Pydantic structured output validation and malformed JSON rejection
- Secret non-leakage on authentication errors and in logs
- Development-only mounting (`200` in dev, `404` in production/staging/test), `503` when unconfigured, lifecycle singleton reuse + shutdown cleanup, and HTTP error mapping

### Phase 3 Coverage (`tests/test_intent_detection.py`, `tests/test_intent_api.py`)
- Single-source alignment between `INTENT_CATALOG` and `IntentName`
- Pre-LLM validation (blank rejection, 4,000-char limit, whitespace normalization)
- Reuse of shared `LLMService.generate_structured` at `temperature=0.0`
- Broad listing queries (`Show all projects`, `Show all tasks`, `Search company documents`, `Show all departments`) succeeding without mandatory filters
- Unresolved reference handling (`Tell me about that department`) requiring clarification
- Independent `is_low_confidence` tracking without forcing clarification
- Deterministic resolution of contradictory LLM outputs (`unsupported`, `ambiguous`, missing fields, spurious missing/clarification values)
- Privacy-safe logging (verifying full user query text never appears in logs)
- `POST /api/v1/intent/detect` validation (`422`), unconfigured (`503`), and upstream error mapping (`429`/`502`/`504`)

### Phase 4 Coverage (`tests/test_skills_and_registry.py`, `tests/test_agent_orchestrator.py`, `tests/test_agent_api.py`)
- `SkillRegistry` unique registration, duplicate rejection, and intent lookup
- Input/output Pydantic validation across `DatabaseSkill`, `APISkill`, `DocumentSkill`, and `BusinessSkill` (plus invalid provider output rejection)
- `SkillSelector` deterministic intent-to-skill mapping without LLM calls
- `validate_and_order_execution_plan` catching duplicate step IDs, missing dependencies, self-dependencies, and cycles, and topologically ordering steps
- Deny-by-default permissions (`ExecutionContext()`, missing permissions, production ignoring `agent_demo_permissions`, HTTP `422` on client-supplied permissions)
- Upstream failure skipping downstream dependent steps (`partial_success`) without invoking `BusinessSkill`
- Grounded response synthesis with `<untrusted_retrieved_data>` framing and deterministic fallback when Gemini synthesis fails
- Clarification and unsupported short-circuit flows with `no_op` traces

### Skill Extensibility Coverage (`tests/test_skill_extensibility.py`)
- Safe `register()`, `unregister()` (enabled-dependent rejection, `force=True` cascade disable, and disabled-dependent allowance), `enable()` dependency checks, `disable()`, and unknown configured skill rejection (`SKILLS_DISABLED` takes precedence over `SKILLS_ENABLED`)
- Deep immutability of `SkillRegistrySnapshot`, `ReadOnlySkillView`, `SkillMetadata.operations`, and `SkillOperationSpec.entity_arg_map`
- Concurrent request isolation across stateless skill executions
- Strict contract validation (non-`BaseSkill`, invalid names, non-`BaseModel` schemas, invalid intents, wildcard permissions, unmapped required inputs, invalid `target_input_field`)
- Priority selection and deterministic alphabetical tie-breaking (single winner executed)
- Startup `validate_all()` checks (missing dependencies, missing operations/fields, `Union`, `bool` vs `int`, `Annotated`, explicit rejection of variadic `tuple[T, ...]` and unrelated structural `BaseModel`s, nullable-to-non-nullable mismatches, circular dependencies)
- Generic `InputBinding` composite skill execution without modifying `SkillSelector`, `SkillExecutor`, or `SkillBasedAgent`
- Immutable per-request `SkillRegistrySnapshot` isolation and `unavailable` vs. `unsupported` distinction

### Phase 5 Stage 5A Coverage (`tests/test_mcp_client.py`)
- `MCPToolAllowlist` explicit registration, duplicate/wildcard rejection, write-blocking in read-only mode, and `ExecutionContext` permission enforcement
- Pre-call `jsonschema` argument validation, missing-tool detection, `is_error` handling with credential/pattern redaction, non-JSON rejection, and `max_payload_bytes` enforcement across `structured_content` and `TextContent`
- Tool timeout handling (zero automatic retries for write tools) and caller `asyncio.CancelledError` propagation
- Concurrent real `mcp==2.3.0` stdio subprocess execution, live health probing, and subprocess environment isolation (only explicit `MCPServerConfig.env` `SecretStr` vars passed; parent secrets excluded)
- Deliberate server termination (`os._exit(1)`) recovery tests: permanent crash marks server unhealthy after at most 1 reconnect without credential leakage while sibling servers keep working and `shutdown()` exits cleanly; transient single crash recovers transparently via 1-shot reconnect

### Phase 5 Stage 5B Coverage (`tests/test_mcp_database_server.py`)
- Runtime Neon `-pooler` DSN validation, `sslmode=require` enforcement on remote hosts, and `Settings` separation/protection of `MCP_DATABASE_URL` vs. `NEON_ADMIN_DATABASE_URL`
- Pooled connection lifecycle (`pool_acquire` → `tx_begin` → `SET TRANSACTION READ ONLY` → `SELECT set_config('statement_timeout', %s, true)` → parameterized `SELECT` → `tx_commit`/`tx_rollback` → `pool_release`), LIKE wildcard escaping, injection resistance, non-`SELECT` rejection, and credential scrubbing in DB errors
- Provisioning separation checks (rejecting missing or shared admin roles; verifying `NOBYPASSRLS`, `pg_auth_members` membership check, `REVOKE ALL`, and table-scoped `GRANT SELECT` grants across `schema_and_seed.sql`)
- Mocked-pool stdio `MCPClientManager` round-trip across all 4 `database_server` tools (`db_get_employee_details`, `db_get_projects`, `db_get_tasks`, `db_get_department_info`), Pydantic validation (`EmployeeRecord`, `ProjectRecord`, `TaskRecord`, `DepartmentRecord`), `db:read` permission enforcement, and startup failure without credential leakage on insecure `MCP_DATABASE_URL` or leaked `NEON_ADMIN_DATABASE_URL`

### Phase 5 Stage 5C Coverage (`tests/test_mcp_api_server.py`, `tests/test_mcp_document_server.py`)
- Exact HTTPS endpoint/host/path allowlisting (rejecting `http://`, IP literals, wildcards, embedded userinfo, non-443 ports, traversal segments) and non-global IP blocking (RFC1918, loopback, link-local, metadata, CGNAT, mapped IPv6, multicast)
- Single-lookup DNS pinning inside `SSRFSafeAsyncTransport` / `_SSRFSafeNetworkBackend`, real TLS handshake verifying SNI and fail-closed CA/hostname validation over the pinned IP, mixed-DNS record rejection before socket creation, redirect blocking (`302`), streamed response byte limits, schema validation, bearer secret scrubbing, `api:read` gating, and stdio `MCPClientManager` round-trip
- Document sandbox validation (`MCP_DOCS_ROOT_DIR`), traversal token blocking (`..`, `/`, `\`, `:`, NUL), symlink/reparse exclusion, TOCTOU-safe descriptor opening (`O_NOFOLLOW`/`dir_fd` on POSIX + `os.fstat(fd)`/`os.lstat` inode verification & swap-race tests + fd-closing assertions across early returns/errors), extension/hidden/size filtering, `.md`/`.json` metadata extraction, `documents:read` gating, and real stdio `python -m app.mcp.servers.document_server` round-trip

### Phase 5 Stage 5D Coverage (`tests/test_mcp_providers_and_wiring.py`)
- Task-local `ContextVar` fail-closed checks (missing `ExecutionContext` rejected), `token` reset on errors, and concurrent `asyncio.gather` permission isolation across `db:read` and `api:read` requests
- Production configuration guards (`MCP_ENABLED=false` rejected in production by default with or without MCP URLs configured; explicit `ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true` exception verified without partial MCP URLs; explicit `provider_mode` logging without secrets; shared admin/runtime role rejection)
- FastAPI `lifespan` startup/shutdown across all 3 MCP servers, HTTP `/api/v1/agent/skills` + `/api/v1/agent/chat` permission checks (`422` on client permissions), partial-startup rollback closing already-started servers, and shutdown-failure isolation ensuring `LLMService.aclose()` still completes
- End-to-end 3-server stdio MCP integration across all 4 skills (`DatabaseSkill`, `APISkill`, `DocumentSkill`, composite `BusinessSkill`), permission denial, partial failure (`partial_success` with dependent `BusinessSkill` skipped), and bounded 1-shot crash recovery

### Phase 6A Coverage (`tests/test_guardrails_unit.py`)
- Input guardrails: imperative prompt injections, Unicode zero-width/NFKC obfuscation, tag breakouts (`</user_query>`), jailbreak personas, privilege escalations, secret submission, advisory LLM escalation-only behavior, and false-positive avoidance on legitimate analytical/policy questions
- Environment-aware PII rules: US SSN, Luhn payment card, phone, external email, unexpected salary defense-in-depth, preservation of business IDs (`EMP-*`/`PRJ-*`/`CUST-*`), and dev-vs-production policy for `@synthetic-demo.local`
- Secret fingerprinting & boundaries: JSON punctuation wrapping, URL query params, newline-split secrets, DSN passwords, structural patterns, and documented non-reconstruction across separate `< 8`-char JSON keys
- Per-step/bundle retrieval sanitization (`summary`, `data`, `sources` provenance preservation, secret-in-source step blocking, bundle size limit) and output validation (`partial_success` honesty, invented entity IDs, prompt leaks, deterministic fallback sanitization)
- Fail-closed guardrail error handling, strict production settings validation, and concurrent async request isolation

### Phase 6B Coverage (`tests/test_guardrails_agent_and_api.py`)
- Production fail-closed constructor checks (`SkillExecutor` and `SkillBasedAgent` reject missing or mismatched `GuardrailsService` instances; FastAPI `lifespan` wires one identical `GuardrailsService` object)
- Pre-intent input screening (`prompt_injection`, `jailbreak`, `tag_breakout`, `secret_leakage`) returning the `GuardrailsService` placeholder `IntentDetectionResult` with zero Gemini calls, plus PII masking prior to Gemini intent classification
- Per-step `SkillExecutor` sanitization and secret blocking *before* downstream `StepInputBinding` (`step_2` skipped on upstream `"blocked"`, scrubbed directives/PII on sanitized upstream output, and sanitized `sources` metadata)
- Final `inspect_retrieved_bundle()` blocking preserving real `intent_result` and executed `trace.steps` without calling Gemini synthesis or leaking blocked content/`sources`
- Output grounding fallback under `partial_success`, LLM output secret blocking, sanitization across `clarification_required` and `failed` skill errors, fail-closed internal errors, concurrent `asyncio.gather` isolation, and FastAPI `/api/v1/agent/chat` E2E verification in both synthetic and 3-server production MCP modes

### Phase 6C Coverage (`tests/test_guardrails_retrieval_protection.py`)
- Safe retrieval preservation (`EMP-*`, `PRJ-*`, source provenance, benign fields such as `password_policy`)
- Credential protection across Unicode zero-width obfuscation (`sk-\u200bproj-...`), structured dict keys (`{"api_key": "..."}`), quoted JSON credential strings, source metadata, and standalone `trace.sources` entries
- Neutralization of tag breakouts (`</untrusted_retrieved_data>`), jailbreaks, privilege escalations, exfiltration directives, and PII inside retrieval summaries, nested data, and `sources` before `StepInputBinding` and synthesis
- Trace and error sanitization (`SkillExecutionError` containing directives, breakout tags, and PII stripped safely without invoking synthesis)
- Cross-field `>= 10`-character configured fragment blocking vs. verified explicit limitation tests (`< 8`-character split chunks across keys and Base64-encoded secrets) and concurrent retrieval isolation

### Phase 6D Coverage (`tests/test_guardrails_hardening_e2e.py`)
- Production `POST /api/v1/intent/detect` enforcement sharing `app.state.guardrails` (malicious inputs blocked before Gemini, PII masked pre-LLM, response fields scrubbed preserving schema, `EMP-*`, and enums)
- Structured JSON logging and traceback scrubbing across message strings, nested dicts, lists, formatted tracebacks, and production PII (including `@synthetic-demo.local`, SSNs, phones, salaries), plus HTTP `502`/`503` provider diagnostic hiding
- `AgentResult.intent_result` free-text sanitization preserving domain IDs and enum fields
- Mixed-context adversarial tests verifying analytical/quoted phrases cannot mask co-occurring imperative attacks, natural `partial_success` acknowledgments, `respond_direct` secret blocking, and production rejection of `guardrails_mask_synthetic_demo_in_production=False`
- Simultaneous FastAPI ASGI `httpx.AsyncClient` HTTP concurrency verifying isolation across `completed`, `blocked`, `pii-sanitized`, and `denied` requests (`X-Request-ID`, `ExecutionContext`, `GuardrailSummary`, `sources`, and statuses)
- Production fail-closed startup verification without `GEMINI_API_KEY` (`/health` 200, `/api/v1/agent/chat` 503 safely), missing `app.state.guardrails` fail-closed `503` on `/api/v1/intent/detect` with zero LLM calls, and early startup log-redactor ordering verification

### Phase 7 Stage 7A Coverage (`tests/test_document_retrieval_stage7a.py`)
- Deterministic UUIDv5 `document_id`, 128-bit `CHK-<32 uppercase hex>` chunk IDs, `source_citation` formatting, nullable `policy_topic`, and `is_synthetic=False` contract compatibility
- NFKC, BOM, control-character, hyphen-wrap, whitespace normalization, and deterministic `"Document"` default section fallback when no headings are present
- Multi-page `.pdf` (`pypdf`) and `.docx` (`python-docx`) extraction (paragraphs, headings, tables, optional `/Subject`), plus monotonic `char_start`/`char_end` overlap chunking
- Adversarial rejection tests: malformed PDFs, non-`%PDF-` headers, encrypted PDFs, zero-text scanned PDFs, `max_pages` overflow, non-ZIP `.docx`, missing `word/document.xml`, macro payloads (`vbaProject.bin`), ZIP path traversal, XXE `<!DOCTYPE`/`<!ENTITY>`, ZIP compression bomb ratios, and blank documents
- `DocumentRepositoryExecutor`, `DocumentSkill`, `build_mcp_server_configs()` Stage 7A env propagation, and real stdio `document_server` roundtrip over `.pdf` and `.docx`

### Phase 7 Stage 7B Coverage (`tests/test_embeddings_stage7b.py`, `test_vector_store_stage7b.py`, `test_vector_ingestion_stage7b.py`)
- Fixed `1536`-d and `2000`-token safety cap enforcement across `Settings`, `EmbeddingRequest`, `LLMService`, `GeminiProvider`, and SQL schema, plus single-pass preflight `count_tokens` validation (`2000` accepted vs `2001` rejected with zero `embed_content` calls across prose, numeric, identifier, and non-ASCII text) and pre-embedding PII/secret blocking
- DDL constraints (`vector(1536)`, nullable `policy_topic`, exact `^CHK-[0-9A-F]{32}$`, `ON DELETE CASCADE`, HNSW cosine index), schema incompatibility preflight detection, `NEON_ADMIN_DATABASE_URL` vs `MCP_DATABASE_URL` separation, read-only transaction enforcement, and gated live Neon test
- Offline ingestion CLI (`scripts/ingest_documents.py`), pipeline-fingerprint idempotency, empty-document protection, mid-batch/revalidation/SQL rollback, unambiguous vs ambiguous rename reconciliation, incomplete-inventory `--prune` abort, bidirectional `is_synthetic` partition isolation, and `--dry-run` behavior

### Phase 7 Stage 7C Coverage (`tests/test_semantic_retrieval_stage7c.py`)
- Controlled MCP semantic & hybrid vector+lexical retrieval across the full indexed PostgreSQL `document_chunks` corpus (including DB-backed FTS/ILIKE retrieval of documents absent from `MCP_DOCS_ROOT_DIR`) using `ReadOnlyDocumentVectorRepository`, `DocumentQueryEmbedder`, metadata filtering, hybrid score ranking (`Dual_Match > Semantic_Only > Lexical_Only`), and real-only/synthetic isolation (`MCP_DOCS_INCLUDE_SYNTHETIC`)
- Runtime MCP env isolation (`NEON_ADMIN_DATABASE_URL` never forwarded; rejected fail-closed in `document_server`), `DocumentSkill` + real stdio `document_server` roundtrip through `SkillBasedAgent`, and `OutputGrounder` exact-combination citation validation (rejecting fabricated `CHK-*`, fake filenames, and cross-record field mix-and-match)
- Insufficient-evidence fallback when `excerpt_count == 0`, retrieval sanitization of indirect prompt injection + PII, fail-closed blocking on secrets inside retrieved excerpts, denied permissions, and MCP timeout `partial_success` preservation

### Phase 8 Stage 8C Backend Contract Coverage (`tests/test_frontend_contract_phase8.py`)
- CORS preflight (`OPTIONS`) and actual `GET /health`, `GET /api/v1/agent/skills`, and `POST /api/v1/agent/chat` enforcement for `http://localhost:5173` and `http://127.0.0.1:5173`, plus blocking of unlisted origins (`http://evil.example`)
- Strict `AgentChatRequest(extra="forbid")` `HTTP 422` rejection verifying `SkillBasedAgent.handle_query` is never invoked when `permissions`, `granted_permissions`, `roles`, `execution_context`, `conversation_history`, or `bypass_guardrails` are supplied
- Server-enforced deny-by-default `"denied"` response and secret/DSN zero-leakage assertions across `/health`, `/api/v1/agent/skills`, and `/api/v1/agent/chat`
- Automated bidirectional OpenAPI/Pydantic vs. `frontend/src/schemas/apiSchemas.ts` parity verification across all enum arrays and all `14` shared schema field sets

## Frontend Tests (`frontend/`, Vitest 5 + React Testing Library)

Run from `frontend/`:

```powershell
npm run typecheck
npm test
npm run build
```

Covers (`8` files, `33` tests):
- `src/tests/apiSchemas.test.ts` — Zod `4.6.7` schema validation (`HealthResponse`, `SkillMetadataList`, `toPublicSkillSummary` stripping internal fields, all `8` `AgentChatResponse` statuses, nullable/defaulted field parity, partial enum record key rejection, and strict extra-field rejection)
- `src/tests/citations.test.ts` — Document (`docs:` / `synthetic_demo_docs:` / `CHK-*`) and non-document source parsing, query normalization parity (`1..4000` chars), and safe `X-Request-ID` generation
- `src/tests/agentApi.test.ts` — Mocked `fetch` tests verifying outbound `{ query }` payload exclusivity, blank query pre-check, `AbortError` -> `"WAIT_ABORTED"` semantics, HTTP `422`/`429`/`502`/`503`/`504` mapping, and `CONTRACT_MISMATCH` handling
- `src/tests/StatusHandling.test.tsx` — `StatusBanner` rendering across all `8` statuses, `used_synthesis_fallback` badge, blocked stage/category, and `ClarificationCard` parameter groups
- `src/tests/ExecutionTracePanel.test.tsx` — Expandable partial trace, step `depends_on`, errors, token usage, and indicative confidence label
- `src/tests/CitationsAndGuardrails.test.tsx` — Document/synthetic/malformed citations, blocked citation suppression, and `GuardrailsPanel` redaction/check toggles
- `src/tests/SecurityAndXss.test.tsx` — Inert text rendering of `<script>` / `<img>` / `<svg>` payloads and `SkillsSidebar` exclusion of permissions/schema identifiers
- `src/tests/App.test.tsx` — Health/skills startup loading, query submission, transcript clearing, `"Stop waiting"` browser wait cancellation, HTTP error retry, clarification prefill, clean initial composer state, invalid submit alerts, and valid-input recovery

## Historical Live Integration Baseline (Phase 7–8)

In the initial Phase 8 baseline (prior to Neon database provisioning in Phase 9A), default mocked runs (`pytest -v` in `backend/`) passed **`271 passed, 4 deselected`** (including `20 passed` in `tests/test_frontend_contract_phase8.py`), with the `4` `@pytest.mark.integration` tests requiring live credentials (`GEMINI_API_KEY`, `MCP_DATABASE_URL`, `NEON_ADMIN_DATABASE_URL`).

---

## Phase 9 Verification & Categorized Evidence (Stages 9A–9C)

Phase 9 added security hardening, bounded concurrency, cancellation safety, deployment packaging, live Neon + pgvector integration, and end-to-end integration verification. To distinguish mocked coverage from live runtime verification, all test evidence is categorized below by execution boundary.

### 1. Mocked Unit, Security Hardening & Contract Tests (`backend/tests/` & `frontend/src/tests/`)

| Suite | Category | Verified Scope |
|---|---|---|
| [test_phase9b2_hardening.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/tests/test_phase9b2_hardening.py) | Unit / Security | Production config validation, SSRF IP/hostname blocking, document symlink rejection |
| [test_phase9b3a_hardening.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/tests/test_phase9b3a_hardening.py) | API / Security | HTTP security headers, trusted-proxy HSTS, streaming 32 KB body cap, recursive log redaction, global 500 handler |
| [test_phase9b3b_hardening.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/tests/test_phase9b3b_hardening.py) | Concurrency / Timeout | Agent (`8`), intent (`16`), and LLM (`12`) semaphores, MCP per-server queue cap (`32`), request deadlines (`45s`/`120s`), cancellation cleanup |
| [test_phase9b4a_hardening.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/tests/test_phase9b4a_hardening.py) | Identity / Dependency Lock | Server-side pluggable `ExecutionContext` resolution, client header/payload permission spoofing rejection |
| [test_phase9b4b_deployment.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/tests/test_phase9b4b_deployment.py) | Packaging / Deployment | Dockerfiles, `.dockerignore`, Compose network/healthcheck/timeout/shutdown configuration |
| [test_stage9c_e2e.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/tests/test_stage9c_e2e.py) | E2E / Subprocess Stdio | Real FastAPI `TestClient` + real stdio `database_server`, `document_server`, and `api_server` over loopback HTTP mock |
| `frontend/src/tests/*` (`8` files, `33` tests) | Frontend Vitest | Zod contract parsing, citation parsing, abort/error mapping, status rendering, XSS escaping, composer recovery |

Latest verified counts (run via `.\.venv\Scripts\python.exe -m pytest -q` in `backend/` and `npm run typecheck; npm test; npm run build` in `frontend/`):
- **Backend default suite:** `319 passed, 5 deselected` (deselected items are the 5 `@pytest.mark.integration` tests)
- **Frontend suite:** `8` test files, `33 passed`, `0` TypeScript errors, clean `vite build`

### 2. Live External Integration Tests (`pytest -m integration -v`)

| Test / Suite | Category | Verified Scope & Result |
|---|---|---|
| `tests/integration/test_llm_live.py` | Live Gemini API | Plain & structured Gemini responses via `LLMService` — **passed** |
| `tests/integration/test_intent_live.py` | Live Gemini API | Live structured intent & entity detection across 6 scenarios — **passed** |
| `tests/integration/test_agent_live.py` | Live Gemini API | Live intent -> DAG skill execution -> grounded synthesis — **passed** |
| `tests/integration/test_mcp_neon_gemini_e2e_live.py` | Live Neon + pgvector + Gemini + Stdio MCP | Full FastAPI -> Guardrails -> Intent -> Custom Agent -> real `database_server` & `document_server` -> `stage9a-verify` Neon branch + Gemini — **passed** (`4 passed, 1 skipped, 319 deselected` with `3-5s` pacing) |
| `tests/test_vector_store_stage7b.py::test_live_neon_pgvector_schema_and_readonly_search` | Admin Neon Schema Test | Intentionally **skipped** when `NEON_ADMIN_DATABASE_URL` is absent from runtime `.env` / `.env.demo` to enforce least privilege |

### 3. Containerized Docker Compose & Operational Verification (Stage 9B-4B & Stage 9C)

- **Clean image builds (`--no-cache`):** Backend (`453MB`, non-root `appuser` `UID 10001`, pinned `requirements-prod.txt`, single `--workers 1` Uvicorn) and frontend (`74.1MB`, non-root `nginxinc/nginx-unprivileged:1.27-alpine`).
- **Live HTTPS reverse-proxy verification (`https://localhost:8443` via Caddy):** `/health`, `/health/ready`, frontend asset serving, oversized request rejection (`40 KB -> HTTP 413`), and live agent chat queries over Compose verified cleanly.
- **Mid-flight graceful shutdown (`SIGTERM`):** Stopping `backend` while an active multi-skill agent request was in flight completed the request cleanly (`HTTP 200`, `status="completed"`, backend stopped in `12.41s`, `exit code 0`) with zero leaked secrets.
- **Known verification boundary:** Automated headless browser verification against `https://localhost:8443/` was blocked by `net::ERR_CERT_AUTHORITY_INVALID` on Caddy's local `tls internal` root certificate; interactive frontend UI rendering was verified against the Vite server in Stage 8B.

