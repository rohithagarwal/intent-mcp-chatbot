# HTTP API Reference

This document specifies all HTTP endpoints exposed by the FastAPI backend ([main.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/main.py)), their request and response schemas, security headers, concurrency limits, and mapped error codes.

---

## 1. Base URLs & Authentication Model

| Access Mode | Base URL | Transport |
|---|---|---|
| **Docker Compose (via Caddy)** | `https://localhost:8443` | HTTPS (`tls internal`), HTTP `:8080` redirects to `:8443` |
| **Direct Local Backend (Dev)** | `http://127.0.0.1:8000` | HTTP loopback |

### Pluggable Identity & Permissions

- [dependencies.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/api/dependencies.py) resolves a frozen server-side `ExecutionContext` (`request_id`, `granted_permissions`).
- In controlled local demonstration mode (`APP_ENV=development`), `resolve_demo_execution_context` grants `AGENT_DEMO_PERMISSIONS` (default: `["db:read", "documents:read", "business:execute", "reports:generate"]`). In non-development environments, it grants `AGENT_GRANTED_PERMISSIONS`.
- Client headers and JSON payloads **cannot** supply or elevate permissions (`AgentChatRequest` enforces `extra="forbid"`).
- `POST /api/v1/intent/detect` uses `get_intent_execution_context` with empty permissions (`frozenset()`).
- In production, email APIs use the verified Auth0 bearer token to derive a principal. The React client obtains an access token for the configured API audience; callers must send it using `Authorization: Bearer <token>`. Draft ownership is derived from verified `iss` and `sub` claims, never request JSON.

---

## 2. Common Middleware Behavior

- **Request Correlation (`X-Request-ID`):** Accepts a valid client header matching `^[A-Za-z0-9._-]{1,64}$` or generates a UUID4; always returns `X-Request-ID` on the response and binds it into redacted logs.
- **Request Body Cap:** Streaming body check rejects requests over `MAX_REQUEST_BODY_BYTES` (`32,768` bytes default) with `HTTP 413`.
- **Security Headers ([middleware.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/middleware.py)):**
  - `X-Content-Type-Options: nosniff`
  - `X-Frame-Options: DENY`
  - `Referrer-Policy: no-referrer`
  - `Permissions-Policy: camera=(), microphone=(), geolocation=()`
  - `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'` (API routes)
  - `Cache-Control: no-store` on `/api/*`
  - `Strict-Transport-Security` emitted strictly in `production` when HTTPS is confirmed (`HTTPS_ENFORCED=true`, TLS termination, or trusted `TRUSTED_PROXY_IPS` CIDR).

---

## 3. Endpoints

### `GET /health`

Lightweight liveness probe confirming the FastAPI event loop is running.

- **Response (`200 OK` — `HealthResponse` in [health.py](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/models/health.py)):**
  ```json
  {
    "status": "ok",
    "app_name": "Intent-Based AI Chatbot with MCP",
    "version": "0.1.0",
    "environment": "development",
    "timestamp": "2026-12-06T12:00:00Z"
  }
  ```

### `GET /health/ready`

Dependency readiness check inspecting Guardrails, `SkillRegistry`, LLM/Agent initialization, stdio MCP server subprocess health, and database connection pool responsiveness via internal `internal://readiness/pool` probes. Returns `200 OK` when ready or `503 Service Unavailable` when degraded (`status="not_ready"`).

- **Response (`ReadinessResponse`):**
  ```json
  {
    "status": "ready",
    "version": "0.1.0",
    "environment": "development",
    "timestamp": "2026-12-06T12:00:00Z",
    "checks": {
      "guardrails": "ok",
      "skill_registry": "ok",
      "llm": "ok",
      "mcp": "ok",
      "database": "ok",
      "mcp_servers": {
        "database_server": "ok",
        "document_server": "ok",
        "api_server": "disabled"
      }
    }
  }
  ```
- Allowed `ComponentStatus` values: `"ok" | "disabled" | "unavailable"`.
- Allowed `DatabaseStatus` values: `"ok" | "not_ready" | "disabled" | "unavailable"`.

### `GET /api/v1/agent/skills`

Returns metadata (`list[SkillMetadata]`) for registered skills without executing any skill or querying external backends.

- **Key fields per skill:** `name`, `description`, `priority`, `enabled`, `supported_intents`, `required_permissions`, `depends_on_skills`, `operations`, `input_schema_name`, `output_schema_name`.
- **Frontend projection:** The React client converts records through `toPublicSkillSummary` in [chat.ts](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/types/chat.ts), omitting internal permission names, dependencies, operation maps, and schema class names from the UI display.

### `POST /api/v1/agent/chat`

Executes the full pipeline: Guardrails input screening -> Intent detection & validation -> Deterministic skill selection & DAG ordering -> Permission enforcement -> MCP/Skill execution -> Output guardrails -> Grounded Gemini synthesis -> Grounding check.

- **Concurrency & Deadline:** Bounded by `MAX_CONCURRENT_AGENT_REQUESTS=8` (`0.25s` semaphore wait -> `503` + `Retry-After: 2`) and `AGENT_REQUEST_TIMEOUT_SECONDS=120.0` (`504`).
- **Request (`AgentChatRequest` — `extra="forbid"`):**
  ```json
  {
    "query": "Compare Rohit Sharma's projects against the project allocation policy"
  }
  ```
  - `query`: string, normalized 1..4000 characters (`validate_and_normalize_query`).

- **Response (`200 OK` — `AgentChatResponse` / `AgentResult`):**
  - `answer: string` — Grounded, PII-screened final user response.
  - `status`: One of 8 values:
    - `"completed"` — All planned steps succeeded (or conversational `respond_direct`).
    - `"partial"` — Multi-step execution succeeded on some steps while non-fatal steps failed or were skipped/denied.
    - `"clarification_required"` — Missing required parameters or low-confidence/ambiguous intent.
    - `"unsupported"` — Intent outside supported workspace capabilities.
    - `"unavailable"` — Downstream provider/LLM/MCP subsystem unavailable or disabled.
    - `"denied"` — Server-side `ExecutionContext` lacks required permission(s) for selected skill(s).
    - `"failed"` — Execution failed with no usable results.
    - `"blocked"` — Request blocked by input or output `GuardrailsService` policy.
  - `intent_result: IntentDetectionResult` (`normalized_query`, `intent`, `entities`, `required_parameters_missing`, `requires_clarification`, `clarification_question`, `is_supported`, `confidence`, `is_low_confidence`, `classification_summary`).
  - `selected_skills: list[str]` — Topological execution order.
  - `clarification_question: string | null`
  - `sources: list[str]` — Citations such as `neon_postgres:projects` or `docs:Synthetic_Project_Allocation_Policy.md#CHK-...`.
  - `execution_trace: ExecutionTrace` — Includes `trace_id`, `request_id`, `intent`, `action`, `selected_skills`, per-step `SkillExecutionRecord` list (`step_id`, `skill_name`, `operation`, `status`, `depends_on`, `latency_ms`, `sources`, `error`), `sources`, `total_latency_ms`, `overall_status`, and optional `guardrails` summary (`GuardrailSummary`).
  - `used_synthesis_fallback: boolean` — `true` if LLM synthesis fell back to deterministic formatted output.
  - `usage: LLMUsage | null` — Input, output, and total token metadata when available.
  - `generated_artifacts: list[ReportArtifactMetadata]` — Downloadable report metadata generated by `ReportGenerationSkill` (`artifact_id`, `title`, `filename`, `report_type`, `report_format`, `content_type`, `size_bytes`, `sha256`, `record_count`, `download_url`, `created_at`, `is_synthetic`).

### `GET /api/v1/reports/{artifact_id}/download`

Downloads a previously generated report artifact produced by `ReportGenerationSkill`.

- **Authorization & Format Checks:** Requires server-side `reports:generate` permission (`403 Forbidden` otherwise) and validates `artifact_id` against `^rep_[A-Za-z0-9_-]{20,48}$` (`403 Forbidden` on malformed IDs, traversal attempts, or integrity mismatch).
- **Integrity & File Delivery:** Resolves through `SecureArtifactStore` using non-symlink checks, `O_NOFOLLOW`, SHA-256 verification, and returns binary/text payload (`200 OK`) with `Content-Type` (`meta.content_type`), `Content-Disposition: attachment; filename="..."`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and `X-Artifact-SHA256`. Returns `404 Not Found` for unknown or expired artifacts.

### `POST /api/v1/intent/detect`

Runs Guardrails input screening and `IntentService` structured classification without selecting or executing skills.

- **Concurrency & Deadline:** Bounded by `MAX_CONCURRENT_INTENT_REQUESTS=16` (`0.25s` semaphore wait -> `503`) and `INTENT_REQUEST_TIMEOUT_SECONDS=45.0` (`504`).
- **Request (`IntentDetectRequest`):** `{"query": "..."}` (`extra="forbid"`, 1..4000 characters).
- **Response (`200 OK` — `IntentDetectResponse`):** All `IntentDetectionResult` fields plus `provider`, `model`, `latency_ms`, and `usage`. Blocked queries return safe `provider="guardrails"`, `model="policy"`, `latency_ms=0.0`.

### `POST /api/v1/llm/test` *(Development Only)*

Mounted **only** when `APP_ENV == "development"` to test plain or structured Gemini connectivity directly via `LLMService`.

- **Request (`LLMTestPromptRequest`):** `prompt` (1..4000 chars), optional `system_instruction` (<=2000 chars), `structured` (bool), `temperature` (0.0..2.0).
- **Response (`LLMTestPromptResponse`):** `provider`, `model`, `structured`, optional `content` / `structured_data`, `usage`, `latency_ms`, `finish_reason`.

---

## 4. Enumerated Intents & Entities

- **Canonical `IntentName` values:** `get_employee_details`, `get_projects`, `get_tasks`, `get_customer_activity`, `search_documents`, `compare_projects_with_policy`, `get_department_info`, `generate_report`, `general_conversation`, `ambiguous`, `unsupported`.
- **Canonical `EntityFieldName` values:** `employee_name`, `employee_id`, `project_name`, `project_id`, `project_status`, `department_name`, `customer_name`, `customer_id`, `task_status`, `policy_topic`, `document_name`, `search_query`, `time_period`, `report_type`, `report_format`, `start_date`, `end_date`, `group_by`, `sort_by`.

---

## 5. Error Status Reference

| HTTP Status | Condition | Safe Detail / Headers |
|---|---|---|
| `413 Payload Too Large` | Request body exceeds `MAX_REQUEST_BODY_BYTES` (`32,768` bytes) | `"Request body exceeds maximum allowed size."` |
| `422 Unprocessable Entity` | Invalid JSON schema, `extra="forbid"` field, or `IntentInputError` | Sanitized validation detail |
| `429 Too Many Requests` | `LLMRateLimitError` from Gemini provider | `"LLM provider rate limit exceeded. Please retry shortly."` |
| `500 Internal Server Error` | Unhandled server exception or `PlanValidationError` | Generic sanitized message; full redacted detail only in server logs |
| `502 Bad Gateway` | `LLMAuthenticationError`, `LLMMalformedResponseError`, or `LLMProviderError` | Non-secret upstream error summary |
| `503 Service Unavailable` | Route concurrency saturation, MCP queue backpressure, or uninitialized service | `Retry-After: 2` on concurrency/MCP saturation |
| `504 Gateway Timeout` | `AGENT_REQUEST_TIMEOUT_SECONDS` (`120s`), `INTENT_REQUEST_TIMEOUT_SECONDS` (`45s`), or `LLMTimeoutError` | `"Agent request exceeded the maximum allowed execution time."` (or intent/LLM equivalent) |
# Email API

See [email-assistant.md](email-assistant.md) for the `/api/v1/email` draft, approval, send, cancel, and history endpoints. These are mock-provider endpoints and are not chat intent actions.
