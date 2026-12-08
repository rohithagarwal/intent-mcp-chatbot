# 16 — API Reference and Data Flow

> **Goal:** Quick-lookup reference of every HTTP route, request/response Pydantic schema, HTTP error mapping, and cross-layer data contract between React (`Zod`) and FastAPI (`Pydantic`).

---

## 1. Endpoint Summary Table

| Method & Path | Purpose | Environment Availability | Protection & Limits |
|---|---|---|---|
| `GET /health` | Liveness check (`app_name`, `version`, `environment`, `timestamp`) | Always | Event-loop only (`0` DB/MCP calls) |
| `GET /health/ready` | Deep readiness probe (`guardrails`, `skill_registry`, `llm`, `mcp`, `database`, `mcp_servers`) | `development`/`test`, OR `production` with matching `X-Readiness-Token` (`404` otherwise) | Constant-time `hmac.compare_digest` + cached/coalesced `internal://readiness/pool` probe |
| `GET /api/v1/agent/skills` | List registered skills (`list[SkillMetadata]`) | Always | Read-only metadata (frontend strips permissions via `toPublicSkillSummary`) |
| `POST /api/v1/agent/chat` | Main chat orchestration (`AgentChatRequest` -> `AgentChatResponse`) | Always | `<= 32,768` bytes; Turnstile + IP + Global (`3` RPM/`100` day); Semaphore `8` (`4` prod); `120s` (`75s` prod) deadline |
| `POST /api/v1/intent/detect` | Standalone intent detection (`IntentDetectRequest` -> `IntentDetectResponse`) | `development`/`test` (or `EXPOSE_INTENT_DETECT_IN_PRODUCTION=true`; `false` on Render prod -> `404`) | Zero-permission `ExecutionContext()`; `screen_input` gated; Semaphore `16` (`6` prod); `45s` (`35s` prod) |
| `POST /api/v1/llm/test` | Direct LLM connectivity test | **`development` ONLY** (`404` otherwise) | Direct `LLMService` text/structured prompt |

---

## 2. Core Payload Contracts (`backend/app/models/` & `frontend/src/schemas/apiSchemas.ts`)

### Request: `POST /api/v1/agent/chat`
```json
{
  "query": "Compare Rohit Sharma's projects with the project allocation policy"
}
```
- Pydantic: `AgentChatRequest` (`extra="forbid"`, `1..4000` chars normalized via `validate_and_normalize_query`)
- Headers sent by SPA: `Content-Type: application/json`, `X-Request-ID`, optional `X-Turnstile-Token`
- Note: Supplying `permissions`, `role`, or `history` in the JSON body triggers **`HTTP 422 Unprocessable Entity`** immediately because of `extra="forbid"`!

### Response: `AgentChatResponse` (`HTTP 200`)
All 9 top-level fields map 1:1 between [`backend/app/agent/schemas.py:L116-138`](../../backend/app/agent/schemas.py#L116-L138) and `AgentChatResponseSchema` in [`frontend/src/schemas/apiSchemas.ts`](../../frontend/src/schemas/apiSchemas.ts):

```json
{
  "answer": "Grounded response text...",
  "status": "completed",
  "intent_result": {
    "normalized_query": "...",
    "intent": "compare_projects_with_policy",
    "entities": { "employee_name": "Rohit Sharma", "policy_topic": "project allocation policy", ... },
    "required_parameters_missing": [],
    "requires_clarification": false,
    "clarification_question": null,
    "is_supported": true,
    "confidence": 0.96,
    "is_low_confidence": false,
    "classification_summary": "..."
  },
  "selected_skills": ["database", "document", "business"],
  "clarification_question": null,
  "sources": [
    "synthetic_demo_database:projects",
    "synthetic_demo_docs:Synthetic_Project_Allocation_Policy.md (Section 2.1 - Concurrent Project Limits) [CHK-...]"
  ],
  "execution_trace": {
    "trace_id": "trace_...",
    "request_id": "...",
    "intent": "compare_projects_with_policy",
    "action": "execute",
    "selected_skills": ["database", "document", "business"],
    "steps": [
      {
        "step_id": "step_1",
        "skill_name": "database",
        "operation": "get_projects",
        "status": "success",
        "depends_on": [],
        "latency_ms": 42.5,
        "sources": ["synthetic_demo_database:projects"],
        "error": null
      }
    ],
    "sources": ["..."],
    "total_latency_ms": 185.2,
    "overall_status": "success",
    "guardrails": {
      "final_action": "allow",
      "blocked_stage": null,
      "blocked_category": null,
      "pii_redactions": 0,
      "secret_findings": 0,
      "retrieval_sanitizations": 0,
      "used_grounded_fallback": false,
      "checks": [ ... ]
    }
  },
  "used_synthesis_fallback": false,
  "usage": { "prompt_tokens": 512, "completion_tokens": 128, "total_tokens": 640 }
}
```

---

## 3. Data Flow Transformations Across Layers

Watch how data changes shape at each hop (so schemas never leak internal DB or prompt internals):

1. **PostgreSQL Row** (`dict_row` from Neon via `database_server`) -> validated into typed Pydantic record (`ProjectRecord`, `EmployeeRecord`, etc.) inside `DatabaseSkill.execute()`.
2. **Skill Result** (`SkillResult(data={"projects": [...]}, sources=[...], is_synthetic=True)`) -> scrubbed by `GuardrailsService.inspect_step_result()` -> copied via `StepInputBinding` into `BusinessSkillInput`.
3. **Serialized Context (`<untrusted_retrieved_data>`)** -> Gemini generates answer -> `OutputGrounder` audits IDs/citations -> redacted answer placed into `AgentChatResponse`.
4. **JSON Wire Response** -> parsed strictly by `AgentChatResponseSchema` in React -> rendered safely as text nodes + parsed `CitationsPanel` pills (`parseSourceAttribution()`).

---

## 4. Complete HTTP Error Code Matrix

| HTTP Status | Raised By | Cause | Client Error Code (`client.ts`) |
|---|---|---|---|
| `400 Bad Request` | `StreamingBodyLimitMiddleware` | Duplicate conflicting `Content-Length` or malformed/negative header | `SERVER_ERROR` |
| `403 Forbidden` | `TurnstileVerifier` | Missing, >2048-char, replayed, hostname-mismatched, or invalid `X-Turnstile-Token` | `FORBIDDEN` |
| `404 Not Found` | `api/health.py` / `main.py` router mounting | Missing/wrong `X-Readiness-Token` in prod, or `/docs` / `/api/v1/llm/test` / disabled `/api/v1/intent/detect` | `SERVER_ERROR` |
| `413 Payload Too Large` | Caddy `max_size 32KB` or `StreamingBodyLimitMiddleware` | Request body exceeds `MAX_REQUEST_BODY_BYTES` (`32,768` bytes) | `SERVER_ERROR` |
| `422 Unprocessable Entity` | FastAPI Pydantic or `IntentInputError` | Missing `query`, extra forbidden JSON fields, >4000 chars, or blank query | `VALIDATION_ERROR` |
| `429 Too Many Requests` | `InMemoryRateLimiter`, `GlobalQuotaLimiter`, or `map_llm_error_to_http(LLMRateLimitError)` | Per-IP burst exceeded, global 3 RPM / 100-day cap hit, or Gemini 429 | `RATE_LIMITED` |
| `500 Internal Server Error` | `UnhandledExceptionSanitizerMiddleware`, `global_server_error_handler`, or `PlanValidationError` | Unexpected server bug (returns strictly generic message) | `SERVER_ERROR` |
| `502 Bad Gateway` | `map_llm_error_to_http` | `LLMAuthenticationError`, `LLMMalformedResponseError`, or `LLMProviderError` | `UPSTREAM_ERROR` |
| `503 Service Unavailable` | `acquire_route_concurrency_permit`, `MCPBackpressureError`, unconfigured services, or Siteverify network fail | Semaphore/MCP queue saturated (`Retry-After: 2`) or startup missing `GEMINI_API_KEY` | `SERVICE_UNAVAILABLE` |
| `504 Gateway Timeout` | `asyncio.wait_for` in route or `LLMTimeoutError` | Request exceeded `120s`/`45s` (`75s`/`35s` prod) or Gemini timeout | `TIMEOUT` |

**Next:** [17 — Configuration and Dependencies](17-configuration-and-dependencies.md)
