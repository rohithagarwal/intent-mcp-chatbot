# 04 — LLM and Gemini Integration

> **Goal:** Understand how the backend talks to Google Gemini (`gemini-3.5-flash-lite` and `gemini-embedding-001`) behind a swappable abstraction layer (`BaseLLMProvider` + `LLMService`), with bounded concurrency, retries, token checks, and rolling rate limiters.

---

## 1. Where Gemini Is Used (And Where It Is NOT Used)

| Operation | Uses Gemini? | Model | File |
|---|---|---|---|
| Structured Intent Classification | Yes | `gemini-3.5-flash-lite` (`temp=0.0`) | [`backend/app/intent/detector.py`](../../backend/app/intent/detector.py) |
| Query Embedding for Hybrid RAG | Yes | `gemini-embedding-001` (`1536` dims) | [`backend/app/retrieval/query_embedder.py`](../../backend/app/retrieval/query_embedder.py) |
| Offline Document Chunk Ingestion | Yes (Admin CLI) | `gemini-embedding-001` (`1536` dims) | [`backend/app/retrieval/ingestion.py`](../../backend/app/retrieval/ingestion.py) |
| Grounded Prose Synthesis | Yes | `gemini-3.5-flash-lite` (`temp=0.2`) | [`backend/app/agent/orchestrator.py`](../../backend/app/agent/orchestrator.py) |
| **Input Screening, Skill Selection, Plan Validation, Permissions, MCP Tool Calls, Grounding Check, Fallback Synthesis** | **NO (Deterministic Python)** | N/A | `guardrails/`, `agent/`, `skills/`, `mcp/` |

---

## 2. Clean Abstraction Layers (`backend/app/llm/` & `services/llm_service.py`)

Rather than scattering `google-genai` SDK calls across routers and agents, the codebase isolates vendor specifics behind four modules:

1. **Contracts ([`llm/base.py`](../../backend/app/llm/base.py), [`llm/schemas.py`](../../backend/app/llm/schemas.py)):** `BaseLLMProvider` defines the async interface (`provider_name`, `default_model`, `default_embedding_model`, `generate(LLMRequest) -> LLMResponse`, `count_input_tokens()`, `embed_texts(EmbeddingRequest) -> EmbeddingResponse`, `aclose()`). Domain schemas (`LLMMessage`, `LLMRequest`, `LLMResponse`, `EmbeddingRequest`, `EmbeddingResponse`, `LLMUsage`, `StructuredLLMResult[T]`) use Pydantic `extra="forbid"`.
2. **Typed Errors ([`llm/exceptions.py`](../../backend/app/llm/exceptions.py)):** Normalizes provider failures into:
   - `LLMConfigurationError` (`retryable=False`)
   - `LLMAuthenticationError` (`retryable=False`)
   - `LLMRateLimitError` (tracks optional `retry_after_seconds`)
   - `LLMTimeoutError` (`retryable=True`)
   - `LLMInputLimitError` (`retryable=False` — e.g., blank text or `> 2000` embedding tokens)
   - `LLMMalformedResponseError` (`retryable=False`)
   - `LLMProviderError` (retryable on `5xx`/transport errors, non-retryable on `4xx`)
3. **Provider Registry Factory ([`llm/factory.py`](../../backend/app/llm/factory.py)):** `_PROVIDER_REGISTRY` maps `"gemini"` -> `GeminiProvider` (`L12-L41`). Allows registering mock or alternative providers cleanly in tests via `register_llm_provider()`.
4. **Resilience Wrapper ([`services/llm_service.py`](../../backend/app/services/llm_service.py)):** Sits between callers (`IntentDetector`, `SkillBasedAgent`, `DocumentQueryEmbedder`, ingestion) and the raw provider.

---

## 3. Inside `GeminiProvider` (`backend/app/llm/providers/gemini.py`)

- **Gemini Developer API Only (`L63-L68`):** Validates `settings.gemini_api_key` (`SecretStr`) is set and instantiates:
  ```python
  genai.Client(
      api_key=api_key,
      vertexai=False,
      http_options=types.HttpOptions(timeout=timeout_ms),
  )
  ```
  `timeout_ms` converts `settings.llm_timeout_seconds` (`>= 1` ms integer).
- **Role & System Instruction Mapping (`_build_contents`, `L261-L286`):** Separates `role="system"` messages into `GenerateContentConfig(system_instruction=...)` and maps `"user"` / `"assistant"` messages into Gemini `types.Content` (`"user"` / `"model"` roles).
- **Structured JSON Outputs (`L93-L95`):** When `request.response_schema` is provided (e.g., `LLMIntentOutput`), sets `response_mime_type="application/json"` and `response_json_schema=schema_dict`.
- **Token Pre-Check & L2-Normalized Embeddings (`L114-L253`):**
  - `count_input_tokens()` calls `self._client.aio.models.count_tokens(...)` and rejects non-int or `<= 0` token counts (`LLMMalformedResponseError`).
  - `embed_texts()` enforces the exact project invariants (`EMBEDDING_DIMENSIONS == 1536`, `EMBEDDING_MAX_INPUT_TOKENS == 2000`), checks token counts **before** calling `embed_content` (so Google never silently truncates text!), disables `auto_truncate`, validates output count matches input count, and L2-normalizes each `1536`-float vector via `_normalize_l2_vector()`.
- **Safe Error Translation (`_translate_error`, `L333-L394`):** Translates `genai_errors.APIError` HTTP codes (`401`/`403` -> auth, `429` -> rate limit, `504` -> timeout, `5xx` -> retryable provider error, `4xx` -> non-retryable) without embedding `GEMINI_API_KEY` or raw HTTP request dumps.

---

## 4. Resilience Mechanics in `LLMService` (`backend/app/services/llm_service.py`)

`LLMService` (`L92-L482`) protects both upstream Google quotas and backend responsiveness:

```text
Caller -> _run_with_llm_permit()
             |-- [1] Check _RollingOperationLimiter (if LLM_OPERATION_LIMITER_ENABLED=true)
             |-- [2] Acquire asyncio.Semaphore(max_concurrent_llm_requests, timeout=10s)
             |-- [3] Call provider async method -> translate unexpected exceptions
             `-- [finally] Release Semaphore BEFORE sleeping on retry backoff!
```

1. **Why Release the Semaphore Before Backoff Sleep?** Look closely at `_execute_with_retry` (`L405-L464`) vs `_run_with_llm_permit` (`L149-L180`). The semaphore is acquired inside `_run_with_llm_permit`, released in `finally` as soon as the attempt returns or raises, and *then* `_compute_retry_delay()` sleeps outside the semaphore! Other concurrent requests are never starved while one request waits out jittered backoff.
2. **Loop-Bound Async Primitives:** Both `_RollingOperationLimiter` and `LLMService._semaphore` bind lazily to the running asyncio event loop so `pytest` creating fresh event loops per test never leaks stale locks/semaphores.
3. **Exponential Backoff with Full Jitter (`_compute_retry_delay`, `L466-L478`):**
   ```text
   cap = min(max_delay_seconds, base_delay_seconds * (2 ** attempt))
   delay = random.uniform(0.0, cap)
   # If LLMRateLimitError specifies retry_after_seconds, honor it boundedly
   ```
4. **Preventing Retry Amplification (`LLM_RETRY_ON_RATE_LIMIT`):** When `llm_retry_on_rate_limit=False` (used in `backend/.env.render.example`), an upstream `429` or local `_RollingOperationLimiter` exhaustion fails fast without retrying and making rate-limit spikes worse.
5. **Structured Validation (`generate_structured`, `L204-L249`):** Strips optional ```` ```json ... ``` ```` code fences (`_extract_json_payload`), parses directly through `response_schema.model_validate_json(...)`, and raises `LLMMalformedResponseError` on invalid JSON or schema violations.
6. **Batch Embedding Pipeline (`embed_texts`, `L251-L351`):**
   - Rejects empty batches or blank strings (`LLMInputLimitError`).
   - Validates `1 <= batch_size <= 100`.
   - When the provider supports `_embed_validated_batch`, runs `count_input_tokens` (inside retry logic!) on every item first (`<= 2000` tokens), then embeds in chunks of `batch_size` (`32` default) under `operation_kind="embedding"` so `LLM_EMBEDDING_RPM` meters embedding calls separately from `LLM_GENERATION_RPM`.

**Next:** [05 — Intent Detection](05-intent-detection.md)
