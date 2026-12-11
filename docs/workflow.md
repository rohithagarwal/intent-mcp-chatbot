# End-to-End Request Lifecycle & Failure Paths

## Email draft and report attachment ownership

The combined report/email intent uses the existing retrieval and report skills. `ReportGenerationSkill` writes to the local symlink-safe store in development or to a private S3-compatible bucket when configured. The artifact byte object and a metadata sidecar (including owner principal) use fixed opaque keys under `reports/<artifact_id>/`; download and attachment paths recheck principal ownership and content hash. The email API owner-scopes create/list/read/edit/approve/cancel/delete and mock history. Approval binds the content digest for the current draft version; send remains a separate mock-only action.

In production, Auth0 Universal Login authenticates the user. The callback returns to `/auth/callback`; the Auth0 React SDK validates state and redeems the authorization code, then the application restores a same-site return path. The React API client requests a short-lived access token for the configured Auth0 custom API audience from the SDK's memory cache and sends it as a bearer token. FastAPI validates the signature against the Auth0 JWKS, the exact issuer and API audience, expiry, issued-at and subject before deriving an `issuer#sub` principal. That principal scopes email drafts, approvals, artifacts and audit events. Production email remains disabled until the Auth0 tenant/allowlists are configured and live Neon PostgreSQL/object-storage restart checks pass.

This document traces the complete 17-step execution lifecycle of a user query through the React frontend, Caddy proxy, FastAPI backend, Guardrails, Intent Detection, Custom Skill-Based Agent, MCP servers, and Gemini.

---

## 1. Sequence Diagram (Happy Path & Key Decision Branches)

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant FE as React SPA (client.ts)
    participant Caddy as Caddy Proxy (:8443)
    participant MW as FastAPI ASGI Middleware
    participant AgentEP as POST /api/v1/agent/chat
    participant GS as GuardrailsService
    participant Intent as IntentDetector (Gemini)
    participant Selector as SkillSelector + Executor
    participant MCP as MCPClientManager -> Stdio Server
    participant Synth as LLMService (Gemini Synthesis)

    User->>FE: Enter query & submit
    FE->>FE: Local normalize & length check (1..4000)
    FE->>Caddy: POST /api/v1/agent/chat {query} + X-Request-ID
    Caddy->>MW: Verify <=32KB, overwrite X-Forwarded-*, forward
    MW->>MW: Set X-Request-ID, check <=32KiB streaming limit
    MW->>AgentEP: Acquire agent semaphore (8, 0.25s) & start 120s timer
    AgentEP->>AgentEP: Resolve server-side ExecutionContext
    AgentEP->>GS: screen_input(query, context)
    alt Input blocked (injection / breakout / secret)
        GS-->>AgentEP: action="block" + placeholder IntentDetectionResult
        AgentEP-->>FE: HTTP 200 (status="blocked", sources=[])
    else Allowed (PII redacted before LLM)
        AgentEP->>Intent: detect_intent(sanitized_query)
        Intent->>Synth: generate_structured(LLMIntentOutput, temp=0.0)
        Intent->>Intent: validate_intent_output() against INTENT_CATALOG
        AgentEP->>Selector: select(intent_result, snapshot)
        alt Unsupported / Clarify / Respond Direct / Unavailable
            Selector-->>AgentEP: Non-execute ExecutionPlan
        else Executable Plan (1+ Skills in DAG order)
            Selector->>Selector: Permission check + bind ContextVar
            Selector->>MCP: call_tool(server, tool, clean_args, context)
            MCP-->>Selector: Validated MCPCallResult
            Selector->>GS: inspect_step_result(step_id, result)
            AgentEP->>GS: inspect_retrieved_bundle(bundle)
            AgentEP->>Synth: Grounded synthesis (untrusted_retrieved_data delimiter)
            AgentEP->>GS: validate_output(answer, bundle, trace)
        end
        AgentEP-->>FE: HTTP 200 AgentChatResponse + security headers
        FE->>User: Render Answer, StatusBanner, Citations, Guardrails, Trace
    end
```

---

## 2. Step-by-Step Request Lifecycle

1. **User submits a query:** Entered in `ChatComposer` ([ChatComposer.tsx](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/components/ChatComposer.tsx)); pressing `Enter` or clicking Send triggers `submitQuery()`.
2. **Frontend validates and submits:** `validateAndNormalizeQuery()` enforces non-blank `1..4000` chars; `sendChatQuery()` ([agentApi.ts](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/api/agentApi.ts)) parses `AgentChatRequestSchema` (transmitting `{ query }` only, never roles/permissions) and adds `X-Request-ID`.
3. **FastAPI receives the request:** Behind Caddy ([Caddyfile](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/deploy/caddy/Caddyfile)), `RequestContextAndSecurityMiddleware` validates/generates `X-Request-ID`, `CORSMiddleware` checks origin, and `StreamingBodyLimitMiddleware` enforces `<= 32768` bytes before/during chunk reads.
4. **Server-side `ExecutionContext` resolved:** `get_request_execution_context` ([dependencies.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/api/dependencies.py)) resolves permissions solely from server config (or optional `app.state.execution_context_resolver`), then `agent_chat_endpoint` acquires an `agent_concurrency_semaphore` permit (`limit=8`, `0.25s` timeout) under a `120.0s` `asyncio.wait_for` deadline.
5. **Input guardrails screen the query:** `GuardrailsService.screen_input()` normalizes Unicode (NFKC + strips zero-width/bidi characters), checks structural injections/tag breakouts/jailbreaks/secrets, and masks personal PII before Gemini sees the prompt.
6. **IntentDetector classifies the request:** Calls `LLMService.generate_structured()` with `LLMIntentOutput` (`temperature=0.0`) using prompts generated from `INTENT_CATALOG`.
7. **Deterministic validation checks the result:** `validate_intent_output()` ([validator.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/intent/validator.py)) enforces catalog invariants (unresolved pronoun detection, required `MissingParameterGroup` checks, `unsupported` safety, indicative-only `confidence` separation).
8. **SkillSelector selects skills:** Captures an immutable `SkillRegistrySnapshot` and selects the top-priority enabled skill matching `IntentName`, expanding `depends_on_skills` if any (e.g., `business` expands to `database` + `document` → `business`).
9. **Custom agent builds ExecutionPlan:** `validate_and_order_execution_plan()` verifies DAG acyclicity, unique step IDs, and typed `StepInputBinding` mappings.
10. **SkillExecutor runs steps:** Topologically iterates steps, verifies `skill.required_permissions <= context.granted_permissions`, resolves upstream `StepInputBinding` values, binds `ExecutionContext` in a task-local `ContextVar`, and validates skill input/output schemas.
11. **MCPClientManager invokes approved MCP servers:** Authorizes `(server_name, tool_name)` against `MCPToolAllowlist`, validates arguments against tool `input_schema` via `jsonschema`, enqueues `_CallCommand` on the target `_MCPServerActor` (`maxsize = max_pending_calls + 8`), and runs over stdio JSON-RPC inside `SET TRANSACTION READ ONLY` (`database_server` / `document_server`) or SSRF-pinned HTTPS (`api_server`).
12. **Retrieved data passes retrieval guardrails:** `inspect_step_result()` scans each step's `summary`, `data`, and `sources` *before* downstream `InputBinding`; `inspect_retrieved_bundle()` verifies combined payload size and trace sources *before* synthesis.
13. **Synthesis framing & Gemini generation:** If retrieved data is present and unblocked, `SkillBasedAgent` wraps sanitized payloads inside `<untrusted_retrieved_data>` delimiters and calls `LLMService.generate_text()` (`temperature=0.2`).
14. **OutputGrounder validates grounding:** Verifies all referenced IDs (`EMP-*`, `PRJ-*`, `TSK-*`, `CUST-*`, `ACT-*`) and document citations (`CHK-*`, document filenames, section/page exact combinations) trace back to retrieved records and checks honesty on partial failures.
15. **Output guardrails inspect final output:** `validate_output()` / `sanitize_final_output()` blocks/scrubs any leaked secrets, prompt markers, or disallowed PII, recording counts in `ExecutionTrace.guardrails`.
16. **API returns structured response:** FastAPI serializes `AgentChatResponse` (including any `generated_artifacts` metadata pointing to `/api/v1/reports/{artifact_id}/download` and `email_draft` created by `EmailAssistantSkill`), attaches security headers (`X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`, `X-Request-ID`), and releases semaphore permits in `finally`.
17. **React renders results, downloads & email workflow:** `chatReducer` appends the response turn; `StatusBanner`, `ClarificationCard`, `ReportArtifactCard`, `EmailDraftCard` (authenticated Bearer Blob downloads via `requestAuthorizedBlob`, full field editing, version-bound approval, mock-only delivery, history, cancel, delete), `CitationsPanel`, `GuardrailsPanel`, and `ExecutionTracePanel` render sanitized text nodes cleanly.

---

## 3. Non-Happy Paths, Failures & Fallbacks

| Scenario | Execution Path & Observable Result |
|---|---|
| **Pre-Intent Blocked Input** | `screen_input` returns `"block"` → Gemini is **never** called → returns `status="blocked"`, `normalized_query="[BLOCKED_BY_GUARDRAILS]"`, `sources=[]`, `steps=[]`. |
| **Clarification Needed** | Missing `MissingParameterGroup` or unresolved reference (`"his tasks"`) → `SkillSelector` outputs `action="clarify"` → `status="clarification_required"`, zero skills run, UI renders `ClarificationCard`. |
| **Unsupported Query** | `is_supported=False` or `intent="unsupported"` → `action="reject_unsupported"` → `status="unsupported"`, zero skills run. |
| **Disabled / Unconfigured Skill** | Supporting skill disabled (e.g., `APISkill` when `MCP_API_ENABLED=false`) → `action="unavailable"` → `HTTP 200` with `status="unavailable"` safely. |
| **Permission Denied** | Missing required permission in server `ExecutionContext` → step marked `"denied"`, downstream dependents `"skipped"`, response `status="denied"`. |
| **Partial Multi-Skill Execution** | E.g., `database` succeeds while `document` crashes/times out → `database="success"`, `document="failed"`, `business="skipped"`, `status="partial"` with honest `OutputGrounder` enforcement. |
| **Gemini Synthesis Failure / Grounding Violation** | `LLMError` during synthesis or fabricated citation caught by `OutputGrounder` → triggers `_build_deterministic_fallback_answer()` (`used_synthesis_fallback=True`, `status="completed"` or `"partial"`). |
| **Overload / Timeout / Size Violations** | Body `> 32KB` (`413`), invalid/over-length query (`422`), semaphore or MCP queue full (`503` + `Retry-After: 2`), route deadline exceeded (`504`), unhandled error (`500` sanitized). Frontend displays `ErrorBanner` with retry button and `X-Request-ID`. |
# Email API workflow

The separate `/api/v1/email` endpoints create and edit process-local drafts. A caller with server-derived `email:approve` permission explicitly approves a version; a separate `email:send` permission is required to run the mock provider. Edits clear approval. Mock delivery is idempotent per draft state and reports that no real email was delivered. See [email-assistant.md](email-assistant.md) for endpoints and limitations.

For the composite report/email intent, the selector orders database and document dependencies before report generation, then binds the generated artifact ID into the email skill. The email skill validates the artifact from the shared secure store before attaching its ID to the draft.
