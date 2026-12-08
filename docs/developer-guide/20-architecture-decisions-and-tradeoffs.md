# 20 — Architecture Decisions and Tradeoffs

> **Goal:** Defend *why* this system was built the way it was. Every major architectural decision below analyzes the problem, the exact codebase choice, alternatives, pros, cons, and when you should change it.

---

### 1. Custom Skill-Based Agent vs. LangGraph / Autonomous ReAct Loop
- **Problem Statement:** How should user intents be routed to databases, documents, APIs, and multi-step business evaluations safely and predictably?
- **Chosen Implementation:** Custom deterministic DAG orchestrator ([`orchestrator.py`](../../backend/app/agent/orchestrator.py), [`selector.py`](../../backend/app/agent/selector.py), [`plan_validator.py`](../../backend/app/agent/plan_validator.py), [`executor.py`](../../backend/app/agent/executor.py)). Gemini only classifies intent (`temp=0.0`) and synthesizes sanitized outputs; Python plans and runs steps.
- **Alternatives Considered:** LangGraph state machines or OpenAI/Gemini autonomous function-calling ReAct loops.
- **Pros:** Finite bounded latency (`<= 120s`), zero uncontrolled tool loops, trivial to audit (`ExecutionTrace`), deterministic permission gates before every step, lean footprint (~1,600 lines with zero heavyweight agent framework lock-in).
- **Cons:** Cannot dynamically invent novel multi-turn tool chains at runtime for unanticipated intents without adding an `IntentName` + `BaseSkill`.
- **When to Change:** If expanding to open-ended autonomous coding, web research, or exploratory multi-turn reasoning where fixed intent catalogs become restrictive.

---

### 2. FastAPI + Async `lifespan` vs. Flask / Django
- **Problem Statement:** The backend runs concurrent I/O across Gemini HTTP requests, Turnstile checks, and stdio JSON-RPC pipes inside a 512 MB single-worker container.
- **Chosen Implementation:** FastAPI (`0.165.1`) + ASGI middleware (`middleware.py`) + `lifespan` ([`main.py`](../../backend/app/main.py)) + `asyncio.Semaphore`.
- **Alternatives Considered:** Sync Flask + Gunicorn threads, or Django + DRF.
- **Pros:** Native `asyncio` pairs cleanly with `mcp==2.3.0` AnyIO stdio actors, `google-genai` async client (`.aio`), `httpx.AsyncClient`, and Pydantic v2 OpenAPI generation.
- **Cons:** Blocking CPU/sync calls inside an endpoint can stall the single event loop if not offloaded (we wrap blocking `socket.getaddrinfo` DNS calls in worker threads inside `api_server.py`).
- **When to Change:** Only if migrating an existing large Django ORM monolith where synchronous ecosystem plugins dominate.

---

### 3. `INTENT_CATALOG` + Structured JSON Output vs. Unconstrained Agent Tool-Calling
- **Problem Statement:** Letting an LLM pick raw tool names + arbitrary arguments creates ambiguity and injection risk.
- **Chosen Implementation:** Fixed 10-intent `INTENT_CATALOG` ([`catalog.py`](../../backend/app/intent/catalog.py)) + `LLMIntentOutput` JSON schema + deterministic `validate_intent_output()` ([`validator.py`](../../backend/app/intent/validator.py)).
- **Alternatives Considered:** Passing MCP tool schemas directly to Gemini `tools=[]` function-calling API.
- **Pros:** Separates natural-language ambiguity resolution (`MissingParameterGroup`, unresolved pronoun detection) from authorization; supports broad queries safely; zero chance of Gemini hallucinating nonexistent tool arguments.
- **Cons:** Adding a new domain action requires updating `IntentName`, `INTENT_CATALOG`, and a `BaseSkill`.
- **When to Change:** When supporting 50+ heterogeneous dynamic external plugins where a fixed enum catalog becomes unwieldy.

---

### 4. Strict Pydantic Schema Validation (`extra="forbid"`) vs. Raw Dictionaries
- **Problem Statement:** Passing untyped `dict`s between API routes, intents, skills, and MCP servers hides typos and allows unexpected fields (like client-supplied `permissions`) to slip through.
- **Chosen Implementation:** Frozen/strict Pydantic v2 models (`ConfigDict(extra="forbid")`) across HTTP models, intents, skill contracts, MCP configs, and guardrails.
- **Alternatives Considered:** Python `TypedDict`, plain `dict`, or `dataclasses` without runtime validation.
- **Pros:** Fail-fast contract enforcement at every boundary; client attempts to inject extra fields (`permissions`, `role`) fail automatically with HTTP `422`.
- **Cons:** Slightly more boilerplate code when defining new skill payloads and domain records.
- **When to Change:** Never for external API or trust boundaries; only relax internally inside tight numerical hot loops if profiling shows serialization bottlenecks.

---

### 5. MCP Stdio Subprocesses vs. In-Process Function Calls
- **Problem Statement:** Should skills import database, document, and CRM HTTP clients directly in the FastAPI process?
- **Chosen Implementation:** Isolated child subprocesses (`database_server`, `document_server`, `api_server`) spawned with `MCPServerConfig.env` allowlists and communicated over stdio JSON-RPC via `_MCPServerActor` ([`client.py`](../../backend/app/mcp/client.py), [`runtime.py`](../../backend/app/mcp/runtime.py)).
- **Alternatives Considered:** Importing `DatabaseQueryExecutor` and `DocumentRepositoryExecutor` directly as Python modules inside FastAPI.
- **Pros:** True OS process isolation for secrets (`database_server` cannot read `GEMINI_API_KEY`; FastAPI cannot see DB pool guts), clean MCP standard conformance, and crash containment (`os._exit(1)` in one server doesn't kill sibling servers or FastAPI).
- **Cons:** Higher complexity (`_MCPServerActor` cancel-scope affinity, IPC serialization overhead, extra ~2 Python subprocess memory footprint in 512 MB RAM).
- **When to Change:** If running in extreme memory-constrained serverless functions (AWS Lambda / sub-256 MB edge workers) where spawning child Python interpreters is unsupported or too slow.

---

### 6. Neon Serverless PostgreSQL + `pgvector` vs. Pinecone / Chroma + Separate DB
- **Problem Statement:** We need both relational company tables (`employees`, `projects`, `tasks`, `departments`) and vector similarity search for policy documents at ₹0.
- **Chosen Implementation:** Single Neon Free PostgreSQL database hosting both relational tables and `document_chunks` (`vector(1536)` + HNSW + GIN FTS) ([`backend/db/`](../../backend/db)).
- **Alternatives Considered:** Neon/SQLite for SQL tables + external Pinecone, Qdrant, or local ChromaDB for vectors.
- **Pros:** Zero second vendor credential/network hop; atomic SQL transactions + foreign keys (`ON DELETE CASCADE`); hybrid cosine vector + PostgreSQL FTS runs in one database round-trip; scales to zero on Neon Free.
- **Cons:** Cold-wake adds ~1–3s after 5 min idle; Neon Free has `1 GB` storage and `100` CU-hours/month ceilings.
- **When to Change:** At tens of millions of high-dimensional vectors where dedicated vector engines outperform single-node `pgvector` HNSW indexes.

---

### 7. Hybrid Semantic + Lexical Retrieval vs. Vector-Only Search
- **Problem Statement:** Pure semantic embeddings sometimes rank general paragraphs too closely and miss exact section titles or acronyms (e.g., `"Section 2.1"`, `"90-day probation"`).
- **Chosen Implementation:** Weighted blend (`0.70` `pgvector` cosine similarity + `0.30` PostgreSQL `to_tsvector`/escaped `ILIKE`) ([`vector_store.py`](../../backend/app/retrieval/vector_store.py), [`document_server.py`](../../backend/app/mcp/servers/document_server.py)).
- **Alternatives Considered:** Vector-only dense retrieval or keyword-only BM25/FTS.
- **Pros:** Combines conceptual recall (*"vacation rules" -> "Annual & Earned Leave Eligibility"*) with exact identifier/clause precision, plus clean offline lexical fallback when Gemini embeddings are unavailable.
- **Cons:** Requires maintaining both an HNSW index and a GIN text index during offline ingestion.
- **When to Change:** Can adjust weights (`RETRIEVAL_SEMANTIC_WEIGHT` / `RETRIEVAL_LEXICAL_WEIGHT`) cleanly via config or add cross-encoder reranking when document count grows into thousands.

---

### 8. Read-Only DB Role (`intent_readonly`) + `SET TRANSACTION READ ONLY` vs. Shared Admin Role
- **Problem Statement:** Even with parameterized queries, using the table-owner Neon role at runtime violates least privilege.
- **Chosen Implementation:** Offline admin provisioning (`NEON_ADMIN_DATABASE_URL`) creates `intent_readonly` (`SELECT`-only grants on 6 tables, `NOBYPASSRLS`) for runtime `MCP_DATABASE_URL`, wrapped per transaction in `SET TRANSACTION READ ONLY` + `5000ms` `statement_timeout`, rejecting admin DSNs inside MCP servers ([`provision_neon_db.py`](../../backend/scripts/provision_neon_db.py), [`database_server.py`](../../backend/app/mcp/servers/database_server.py)).
- **Alternatives Considered:** Connecting backend runtime with the Neon owner DSN and relying solely on application code not to write SQL mutations.
- **Pros:** Enforced by Postgres itself (`ReadOnlySqlTransaction` error on any accidental write), preventing DDL/DML even if a severe application bug occurred.
- **Cons:** Requires an explicit offline setup step (`provision_neon_db.py`) whenever schema changes.
- **When to Change:** Never relax for read-only assistants; if write features are added later, put writes behind separate authenticated write roles and explicit write-mode MCP allowlists.

---

### 9. Multi-Stage Guardrails vs. Single System-Prompt Instruction
- **Problem Statement:** Telling an LLM *"please don't leak secrets or hallucinate"* inside one system prompt easily breaks under prompt injection or retrieval poisoning.
- **Chosen Implementation:** Dedicated [`GuardrailsService`](../../backend/app/guardrails/service.py) running across input (`screen_input`), per-step data (`inspect_step_result`), combined bundle (`inspect_retrieved_bundle`), embedding (`sanitize_embedding_inputs`), output (`OutputGrounder`), and logging (`set_log_redactors`).
- **Alternatives Considered:** System prompt rules alone, or a single regex filter at the API edge.
- **Pros:** Blocks indirect prompt injections embedded inside documents *before* `BusinessSkill` runs, prevents secret reflection via ephemeral HMAC digests, and catches fabricated IDs/citations post-synthesis.
- **Cons:** Adds code maintenance surface and deterministic regex tuning complexity (`patterns.py` analytical-context exceptions).
- **When to Change:** Evolve by plugging in an organization-specific semantic classifier (`guardrails_llm_classifier_enabled=true`) or DLP service on top of deterministic layers.

---

### 10. Grounded Synthesis Fallback vs. Failing on LLM/Grounding Error
- **Problem Statement:** On free-tier Gemini quotas (`429`) or when `OutputGrounder` catches a fabricated project ID in Gemini's prose, returning an empty HTTP 500 throws away already-retrieved database/document facts!
- **Chosen Implementation:** `SkillBasedAgent._build_deterministic_fallback()` ([`orchestrator.py:L844-896`](../../backend/app/agent/orchestrator.py#L844-L896)) renders verified retrieved records cleanly and marks `used_synthesis_fallback=True`.
- **Alternatives Considered:** Returning `HTTP 502/429` or `status="failed"` whenever synthesis fails or fails grounding.
- **Pros:** Higher reliability during mentor demos/rate-limit bursts while maintaining 100% zero-hallucination guarantees.
- **Cons:** Fallback phrasing reads like a structured report rather than conversational prose.
- **When to Change:** If the product mandates conversational rewrite fidelity (e.g., voice UI), retry with a secondary fallback LLM model before falling back to structured text.

---

### 11. React SPA + Zod Runtime Contracts vs. Server-Side Templates (Jinja / SSR)
- **Problem Statement:** We need rich interactive trace inspection (`ExecutionTracePanel`, `GuardrailsPanel`, `CitationsPanel`), cold-start countdown UX, `"Stop waiting"` aborts, and Turnstile widgets.
- **Chosen Implementation:** React `18.3` + TypeScript SPA hosted statically on Cloudflare Pages Free, validating all responses via `zod` `z.strictObject(...)` ([`apiSchemas.ts`](../../frontend/src/schemas/apiSchemas.ts)).
- **Alternatives Considered:** FastAPI Jinja2 HTML templates or Next.js SSR.
- **Pros:** Zero server rendering load on the 512 MB Render backend; edge CDN caching on Cloudflare Pages; strict client-side contract drift detection; safe JSX escaping without `dangerouslySetInnerHTML`.
- **Cons:** Requires explicit CORS configuration and build-time CSP header generation (`securityHeaders.ts`).
- **When to Change:** If public SEO indexing of pre-rendered pages becomes a requirement.

---

### 12. Turnstile + Per-IP + Global Rolling Quota vs. Open Public Endpoint
- **Problem Statement:** A public `₹0` demo exposing a Google Gemini API key could otherwise be drained or abuse-spammed by bots within minutes.
- **Chosen Implementation:** Three-layer `enforce_public_abuse_protection()` ([`abuse_protection.py`](../../backend/app/api/abuse_protection.py)): Cloudflare Turnstile (`403` preflight before spend) -> Per-IP token bucket (`10` RPM, burst `4`) -> `GlobalQuotaLimiter` (`3` RPM rolling, `100`/UTC day).
- **Alternatives Considered:** Leaving the public URL open, or gating the entire app behind OAuth login that prevents effortless mentor testing.
- **Pros:** Frictionless 1-click mentor demo without user signup, while blocking headless spam bots and protecting free Gemini quotas.
- **Cons:** In-memory limiters reset when Render sleeps; leaving `TRUSTED_PROXY_IPS=[]` groups visitors into Render's ingress bucket for per-IP checks (though Turnstile + global 3 RPM still protect capacity).
- **When to Change:** Immediately add OIDC/SSO JWT authentication + Redis-backed limiters before connecting real company data.

---

### 13. Single Uvicorn Worker (`--workers 1`) vs. Multi-Worker Processes
- **Problem Statement:** Render Free gives `512 MB` RAM and `0.1` shared CPU; meanwhile each backend worker spawns 2 child MCP Python processes (`database_server` + `document_server`).
- **Chosen Implementation:** Single worker (`--workers 1` in `backend/Dockerfile:L51`), keeping 1 Uvicorn + 2 MCP processes = 3 Python interpreters (~`92 MiB` idle, ~`292 MiB` peak).
- **Alternatives Considered:** `--workers 2` or `--workers 4`.
- **Pros:** Safely fits `512 MB` RAM without OOM kills; bounds Neon pools cleanly (`<= 4` connections on Render); keeps in-memory rate limits and `_MCPServerActor` pools shared cleanly.
- **Cons:** Cannot scale across multiple CPU cores or host replicas without externalizing state.
- **When to Change:** When upgrading beyond single-container free hosting — move rate limits/replay cache to Redis, keep `--workers 1` per pod, and scale horizontally by pod count behind a load balancer.

---

### 14. Stateless Per-Query API vs. Server-Side Session Memory
- **Problem Statement:** Should FastAPI store multi-turn chat transcripts in memory or Postgres so users can say *"now filter those by active"*?
- **Chosen Implementation:** Strictly stateless API (`AgentChatRequest` takes only `{"query"}`); transcript lives solely in browser React state ([`chatContext.tsx`](../../frontend/src/state/chatContext.tsx)).
- **Alternatives Considered:** Server-side Redis/Postgres conversation history passed into intent & synthesis prompts.
- **Pros:** Zero server memory leak across anonymous users, zero stale/poisoned cross-turn prompt injection carry-over, works seamlessly across Render sleep/restart cycles, and forces explicit unambiguous queries (cleanly tested via `ClarificationCard` `"Edit previous query"`).
- **Cons:** Follow-up pronouns (*"tell me about that department"*) require restating the entity rather than relying on prior turns.
- **When to Change:** Once authenticated user sessions (`ExecutionContextResolver`) and scoped Postgres/Redis session storage with per-user retention policies are added.

---

### 15. Free-Tier Hosting (Cloudflare Pages + Render Free + Neon Free) vs. Paid Kubernetes / Cloud Run
- **Problem Statement:** Host a live publicly shareable mentor demonstration at strictly ₹0 cost while maintaining genuine HTTPS, CSP, DB role isolation, and real cloud LLMs.
- **Chosen Implementation:** Cloudflare Pages Free (`frontend`) + Render Free Docker (`backend`) + Neon Free (`demo-public`) + Google Gemini Free Developer API.
- **Alternatives Considered:** AWS ECS/EKS, Google Cloud Run (paid/billing-card tiers), or localhost-only demo.
- **Pros:** ₹0 operational cost, real HTTPS/CSP/CORS/Turnstile/Neon `-pooler` TLS behavior, shareable public link (`https://intent-mcp-chatbot.pages.dev`).
- **Cons:** 15-minute Render sleep (`60–90s` cold start), 5-minute Neon sleep (`1–3s` wake), no SLA, ephemeral RAM limiters, no Neon Protected Branches or IP Allowlists.
- **When to Change:** Any real organizational workload, SLA requirement, or confidential dataset.

**Next:** [21 — Known Limitations and Future Improvements](21-known-limitations-and-future-improvements.md)
