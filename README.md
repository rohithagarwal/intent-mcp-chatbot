# Intent-Based AI Chatbot with MCP, Guardrails & Custom Skill-Based Agent

An internal employee-support AI assistant built with **React + TypeScript + Vite**, **FastAPI**, a deterministic **Custom Skill-Based Agent** (no LangGraph), the **official Model Context Protocol (MCP) Python SDK**, **Neon PostgreSQL + `pgvector`**, and the **Google Gemini Developer API** (`google-genai`).

---

## 1. Project Overview

Modern enterprise assistants need more than a raw chat completion loop: user questions must be validated safely, routed deterministically across structured databases, policy documents, and external APIs with strict least-privilege enforcement, and grounded in verifiable sources without exposing credentials or allowing arbitrary code/SQL generation.

This demonstration project models a production-hardened internal support assistant operating over fictional company data (`EMP-*`, `PRJ-*`, `TSK-*`, synthetic policies) while separating runtime security boundaries from external/organizational identity and administrative database provisioning.

---

## 2. Problem Statement

Directly giving an LLM unrestricted function calling or database credentials introduces critical risks:
- Unpredictable multi-step loops and non-deterministic tool selection.
- Prompt injection via user input or poisoned retrieved documents triggering unauthorized writes or data exfiltration.
- Tight coupling between UI, LLM SDKs, database schemas, and downstream services.
- Fragile handling of cold database starts, API rate limits, oversized payloads, and mid-flight disconnects.

---

## 3. Project Objectives

1. Interpret natural-language employee support queries safely with schema-validated intent detection.
2. Route execution through a deterministic, dependency-aware **Custom Skill-Based Agent** (`SkillSelector` → DAG validator → `SkillExecutor`).
3. Standardize all external data access behind isolated, read-only **MCP stdio servers** (`database_server`, `document_server`, optional `api_server`).
4. Enforce fail-closed input, retrieval, and output security via a centralized `GuardrailsService`.
5. Ground policy answers in verifiable document chunk citations (`CHK-*`) using Neon PostgreSQL + `pgvector` hybrid retrieval.
6. Package the system reproducibly in non-root **Docker Compose** containers fronted by **Caddy**.

---

## 4. Key Features

- **Deterministic Intent & Entity Engine:** Single-source `INTENT_CATALOG` with `LLMService.generate_structured()`, `IntentValidator`, unresolved-reference detection, and clear clarification prompts.
- **Custom Skill-Based Agent:** Registered `DatabaseSkill`, `DocumentSkill`, `APISkill`, and composite `BusinessSkill` (`database` + `document` → `business` DAG via `InputBinding`).
- **Isolated Read-Only MCP Subprocesses:** Dedicated actor tasks per stdio server, explicit `MCPToolAllowlist`, `jsonschema` input checks, bounded queues (`32`), and 1-shot read reconnect recovery.
- **Centralized Fail-Closed Guardrails:** Pre-LLM Unicode/tag-breakout/jailbreak screening, HMAC secret fingerprinting, environment-aware PII masking, per-step and combined bundle retrieval sanitization, and `OutputGrounder` citation verification.
- **Production Concurrency & Backpressure:** Per-route (`8` agent, `16` intent), LLM (`12`), and MCP queue (`32`) limits, streaming `32 KiB` body cap, `120s`/`45s` request deadlines, ASGI security headers, and graceful `SIGTERM` drain.
- **Contract-Validated React UI:** Typed Zod 4 schemas matching OpenAPI, read-only public skills sidebar, 8-status handling, citation cards, expandable `ExecutionTrace`, and inert text rendering (zero `dangerouslySetInnerHTML`).

---

## 5. Technology Stack

| Layer | Technology / Package |
|---|---|
| **Frontend** | React `18.3.1`, TypeScript `5.7.3`, Vite `6.2.0`, Zod `4.6.7`, Vitest `5.1.2` |
| **Backend API** | FastAPI `0.165.1`, Starlette `1.10.0`, Pydantic `2.14.4`, Uvicorn `0.55.0` (`uvloop` on Linux) |
| **LLM & Embeddings** | Official Google Gemini Developer API SDK (`google-genai==1.75.0`), `gemini-3.5-flash-lite`, `gemini-embedding-001` (`1536`-d) |
| **MCP Integration** | Official MCP Python SDK (`mcp==2.3.0`, stdio transport) |
| **Database & Vectors** | Neon PostgreSQL, `pgvector==0.4.2` (HNSW cosine + GIN FTS), `psycopg[binary]==3.3.9`, `psycopg-pool==3.3.3` |
| **Document Parsing** | `pypdf==6.21.4`, `python-docx==1.2.0` |
| **Containers & Proxy** | Docker multi-stage (`python:3.12-slim`, `node:22-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`), `caddy:2.9-alpine` |

---

## 6. Architecture Overview

```mermaid
flowchart LR
    Browser["Browser (React SPA)"] -->|"HTTPS :8443"| Caddy["Caddy Reverse Proxy"]
    Caddy -->|"Static SPA /*"| Nginx["Frontend Container (Nginx :8080)"]
    Caddy -->|"/api/* & /health*"| FastAPI["FastAPI Backend (1 Uvicorn Worker :8000)"]
    FastAPI --> Guardrails["Centralized GuardrailsService"]
    FastAPI --> Intent["IntentDetector (Gemini Structured)"]
    FastAPI --> Agent["SkillBasedAgent & SkillExecutor"]
    Agent -->|"stdio JSON-RPC"| DBMCP["database_server MCP"]
    Agent -->|"stdio JSON-RPC"| DocMCP["document_server MCP"]
    Agent -.->|"Optional HTTPS + SSRF Pin"| APIMCP["api_server MCP (Disabled by Default)"]
    DBMCP -->|"SELECT-only (-pooler TLS)"| Neon[("Neon PostgreSQL + pgvector")]
    DocMCP -->|"SELECT-only (-pooler TLS)"| Neon
    DocMCP -->|"Embeddings / Query"| Gemini["Google Gemini Developer API"]
    Intent --> Gemini
    Agent -->|"Grounded Synthesis"| Gemini
```

---

## 7. Request Lifecycle (Summary)

1. React validates the query locally and sends `{ "query": "..." }` with `X-Request-ID` to `POST /api/v1/agent/chat`.
2. Caddy enforces the edge `32 KB` body limit, overwrites forwarded headers (`X-Forwarded-Proto`), and forwards to FastAPI.
3. FastAPI ASGI middleware enforces streaming body size (`32 KiB`), attaches security headers, and binds request ID context.
4. `get_request_execution_context` resolves server-side `ExecutionContext` permissions (clients cannot supply permissions).
5. `GuardrailsService.screen_input()` checks for prompt injection, tag breakouts, secrets, and PII before calling Gemini.
6. `IntentDetector` + `IntentValidator` classify the query deterministically using `INTENT_CATALOG`.
7. `SkillSelector` plans a validated skill DAG (e.g., `database` + `document` → `business`), enforcing permissions in `SkillExecutor`.
8. `MCPClientManager` invokes allowlisted tools on isolated stdio MCP subprocesses.
9. `GuardrailsService` sanitizes per-step and combined retrieved outputs; `OutputGrounder` verifies IDs, partial honesty, and exact `CHK-*` citations across Gemini synthesis (with deterministic fallback on LLM failure).
10. FastAPI returns `AgentChatResponse`; React renders the status, answer, citations, guardrails summary, and expandable `ExecutionTrace`.

See [docs/workflow.md](docs/workflow.md) for the complete 17-step trace and sequence diagram.

---

## 8. Skill-Based Execution & MCP Integration

- **Custom Skill-Based Agent ([docs/architecture.md](docs/architecture.md)):** Each capability implements `BaseSkill` (`DatabaseSkill`, `DocumentSkill`, `APISkill`, `BusinessSkill`) validated at startup by `SkillRegistry`. Planning is deterministic without LLM recursion or LangGraph overhead; multi-skill dependency resolution uses `StepInputBinding` DAG topological sorting.
- **MCP Integration ([docs/mcp_reference.md](docs/mcp_reference.md)):** Every external dependency runs as a separate child process over stdio (`_MCPServerActor`), isolating secrets (`NEON_ADMIN_DATABASE_URL` excluded and rejected), validating tool schemas (`jsonschema`), enforcing `MCPToolAllowlist`, and keeping database reads inside `SET TRANSACTION READ ONLY`.

---

## 9. Guardrails & Security Overview

All input screening, secret fingerprinting (HMAC-SHA256 digests), environment-aware PII redaction, retrieved-content sanitization, citation/ID grounding, HTTP security headers, SSRF DNS-pinning, document non-symlink descriptor checks, and structured JSON log redaction are enforced centrally by `GuardrailsService` and ASGI middleware. See [docs/security.md](docs/security.md) for exact controls and honest boundaries.

---

## 10. Document Retrieval & Citations

Offline ingestion (`backend/scripts/ingest_documents.py`, using `NEON_ADMIN_DATABASE_URL` outside runtime) extracts text from `.pdf`, `.docx`, `.md`, `.txt`, and `.json` files, chunks with character overlap, assigns UUIDv5 `document_id` and 128-bit `CHK-<32 uppercase hex>` IDs, validates `count_tokens <= 2000`, embeds via `gemini-embedding-001` (`1536`-d), and populates `documents` + `document_chunks` (`vector(1536)` + HNSW + GIN FTS). At runtime, `document_server` executes read-only hybrid semantic + lexical retrieval over `MCP_DATABASE_URL` and local sandboxed docs, verified by `OutputGrounder`.

---

## 11. Database & Frontend Overview

- **Database Architecture:** Role-separated Neon PostgreSQL (`NEON_ADMIN_DATABASE_URL` for offline DDL/ingestion only; `intent_readonly` role via PgBouncer `-pooler` TLS for runtime `database_server` and `document_server`). Synthetic demo tables: `departments` (3), `employees` (3), `projects` (4), `tasks` (3), plus `documents` and `document_chunks`.
- **Frontend (`frontend/`):** React SPA with `HeaderBar`, read-only `SkillsSidebar` (strips internal permissions), `ChatTimeline`, `ChatComposer` (including browser `"Stop waiting"` via `AbortController`), 8-status `StatusBanner`, `ClarificationCard`, `CitationsPanel`, `GuardrailsPanel`, `ExecutionTracePanel`, and `ErrorBanner`.

---

## 12. Repository Documentation Map

- [Architecture Guide](docs/architecture.md) — System design, Mermaid diagrams, DAG & MCP internals, concurrency, custom agent rationale
- [Request Workflow](docs/workflow.md) — Complete 17-step lifecycle, sequence diagram, clarification/partial/fallback paths
- [Security & Guardrails](docs/security.md) — Implemented controls, Guardrails diagram, PII/SSRF/FS guarantees & limitations
- [Deployment Guide](docs/deployment.md) — Docker Compose + Caddy local setup, env vars, troubleshooting, SIGTERM behavior
- [API Reference](docs/api_reference.md) — FastAPI routes, Pydantic schemas, response statuses, error mappings
- [MCP Reference](docs/mcp_reference.md) — MCP servers, tool allowlist, schemas, pools, subprocess isolation
- [Testing Report](docs/testing.md) — Stage-by-stage verified test results, unit/live/Docker/SIGTERM/browser evidence
- [Mentor Demo Guide](docs/mentor_demo.md) — Reproducible 7–8 minute walkthrough, exact queries, fallback plan
- [Mentor Technical Q&A](docs/mentor_technical_qa.md) — Deep architectural Q&A grounded in actual implementation
- [Known Limitations](docs/known_limitations.md) — Current, demonstration, and future integration limitations

---

## 13. Local Development Setup (Windows PowerShell)

```powershell
# --- Backend ---
python -m venv backend\.venv
.\backend\.venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
Copy-Item backend\.env.example backend\.env
# Edit backend\.env to configure GEMINI_API_KEY (and optional MCP_DATABASE_URL for MCP mode)

cd backend
uvicorn app.main:app --reload

# --- Frontend (separate terminal) ---
cd frontend
npm ci
npm run dev   # http://127.0.0.1:5173 (proxies /api and /health -> 127.0.0.1:8000)
```

---

## 14. Docker Deployment Instructions (Recommended Demo Stack)

See [docs/deployment.md](docs/deployment.md) for complete prerequisites, Caddy local certificate notes, and troubleshooting:

```powershell
# 1. Create runtime demo config (never commit backend/.env.demo or add NEON_ADMIN_DATABASE_URL)
Copy-Item backend\.env.demo.example backend\.env.demo
# Edit backend\.env.demo: set GEMINI_API_KEY and restricted Neon -pooler MCP_DATABASE_URL

# 2. Validate, build, and start all 3 containers (backend, frontend, caddy)
docker compose -f deploy/compose.yml config --quiet
docker compose -f deploy/compose.yml up --build -d --wait

# 3. Access UI & API locally via Caddy HTTPS (accept local self-signed cert warning once)
#    https://localhost:8443/
#    https://localhost:8443/health/ready

# 4. Graceful shutdown (SIGTERM + 45s backend grace period)
docker compose -f deploy/compose.yml down
```

---

## 15. Environment Configuration Summary

Runtime configs live in `backend/.env` (local uvicorn) or `backend/.env.demo` (Docker Compose, built from [backend/.env.demo.example](backend/.env.demo.example)). Runtime containers must contain **only** `GEMINI_API_KEY` and restricted read-only `MCP_DATABASE_URL`, never `NEON_ADMIN_DATABASE_URL`. Frontend config ([frontend/.env.example](frontend/.env.example)) leaves `VITE_API_BASE_URL` blank for relative same-origin routing and holds zero secrets.

---

## 16. Testing & Demo Instructions

```powershell
# Backend offline unit, guardrail, MCP subprocess & API suites (319 passed, 5 integration deselected)
cd backend; pytest -q

# Live Gemini + Neon stage9a-verify integration tests (requires GEMINI_API_KEY & MCP_DATABASE_URL)
cd backend; pytest -m integration -v

# Frontend TypeScript check, Vitest suite (33 passed), and production Vite build
cd frontend; npm run typecheck; npm test; npm run build
```

For the live 7–8 minute walkthrough script and exact demo queries, follow [docs/mentor_demo.md](docs/mentor_demo.md).

---

## 17. Known Limitations & Future Improvements

- **Summary of Current Limits:** External CRM (`api_server`) is disabled in Compose (`MCP_API_ENABLED=false`) and verified via test-scoped `MockTransport`; headless browser E2E against `https://localhost:8443` was blocked by untrusted local Caddy CA certs; `stage9a-verify` branch carries a temporary TTL (expires Dec 13, 2026); free-tier Gemini RPM limits require pacing rapid requests; enterprise SSO/auth is deferred (`get_request_execution_context` provides the pluggable server-side seam). See [docs/known_limitations.md](docs/known_limitations.md).
- **Future Work:** Organizational SSO/JWT integration into `get_request_execution_context`, real HTTPS CRM connection, cloud hosting with ACME public DNS TLS (`APP_ENV=production`, `HTTPS_ENFORCED=true`), Playwright E2E CI pipeline, and distributed Redis rate limiting if horizontally scaled.
