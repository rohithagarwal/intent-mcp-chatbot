# Intent-Based AI Chatbot with MCP

> A stateless, deterministic, guardrail-enforced enterprise assistant powered by **FastAPI**, **React + TypeScript + Zod**, **Google Gemini**, **Model Context Protocol (`mcp==2.3.0`) over stdio**, and **Neon Serverless PostgreSQL + `pgvector`**.

**Live Public Demo (Synthetic Data Only):**
- **Frontend (Cloudflare Pages):** https://intent-mcp-chatbot.pages.dev
- **Backend API (Render Free Docker):** https://intent-mcp-chatbot-api.onrender.com
- **Repository:** https://github.com/rohithagarwal/intent-mcp-chatbot

---

## 1. Architecture at a Glance

```mermaid
flowchart LR
    UI["React 18 SPA + Zod + Turnstile"] -->|"HTTPS POST /api/v1/agent/chat"| API["FastAPI Backend (--workers 1)"]
    API -->|"1. Screen Input"| GS["GuardrailsService (Input, Step, Bundle, Output)"]
    GS -->|"2. Structured JSON (temp=0.0)"| Intent["IntentDetector -> IntentValidator"]
    Intent -->|"3. Topological DAG Plan"| Agent["SkillBasedAgent -> SkillExecutor"]
    Agent -->|"stdio JSON-RPC (_MCPServerActor)"| DBM["database_server MCP"]
    Agent -->|"stdio JSON-RPC (_MCPServerActor)"| DOCM["document_server MCP"]
    DBM -->|"SELECT + SET TRANSACTION READ ONLY"| Neon[("Neon PostgreSQL + pgvector (intent_readonly)")]
    DOCM -->|"Hybrid HNSW + GIN FTS + :ro Docs"| Neon
    GS <-->|"Grounded Synthesis + Fallback"| Gemini["Google Gemini API"]
```

- **Custom Skill-Based Agent (No LangGraph):** Gemini handles only structured intent classification (`IntentDetector`), query embeddings (`DocumentQueryEmbedder`), and grounded prose synthesis (`SkillBasedAgent`). Deterministic Python owns validation, skill selection, DAG topological ordering, `StepInputBinding`, and deny-by-default permissions across `database`, `document`, `api`, `business`, `report_generation`, and `email_assistant`.
- **Multi-Format Report Generation (`ReportGenerationSkill`):** Produces deterministic downloadable files in **7 formats** (`pdf` via ReportLab, `xlsx` via openpyxl, `docx` via python-docx, `pptx` via python-pptx, `csv` via pandas, `json`, and `md`) backed by verified synthetic workplace records (`120` employees, `10` departments, `85` projects, `380` tasks, `720` timesheets, `18` policy documents under `backend/data/synthetic/`) and served through permission-checked, SHA-256-verified `/api/v1/reports/{artifact_id}/download` with opaque `rep_*` IDs and OIDC principal ownership.
- **Email Assistant (`EmailAssistantSkill`, Mock-Only):** Routes `draft_email` and `generate_report_and_draft_email` through the same agent pipeline, resolves recipients via `RecipientResolutionService`, grounds project summaries from synthetic workplace records, persists drafts/versions/approvals/deliveries/audits via `psycopg_pool.ConnectionPool` (PostgreSQL in production, SQLite in local dev), attaches durable S3/local PDF/XLSX reports, enforces `GuardrailsService` + rate limiting, and renders full edit/approve/mock-send/cancel/delete/history controls in [`EmailDraftCard.tsx`](frontend/src/components/EmailDraftCard.tsx). See [`docs/email-assistant.md`](docs/email-assistant.md).
- **Isolated Read-Only MCP Subprocesses:** `database_server` and `document_server` run as isolated stdio child processes under `MCPClientManager` + `MCPToolAllowlist` (`allow_writes=False`). `api_server` (CRM REST) is disabled by default (`MCP_API_ENABLED=false`).
- **Defense-in-Depth Security:** Pre-LLM injection & secret screening (ephemeral HMAC fingerprints), PII masking, `intent_readonly` Neon queries (`-pooler` TLS), symlink/TOCTOU-hardened document reads, `<untrusted_retrieved_data>` delimiters, `OutputGrounder` citation checks, and deterministic fallback synthesis (`used_synthesis_fallback=true`).

---

## 2. Developer Learning Guide (`docs/developer-guide/`)

If you want to understand every file, design decision, and request flow from scratch:
- **Start Here:** [`00-project-overview.md`](docs/developer-guide/00-project-overview.md) & [`01-system-architecture.md`](docs/developer-guide/01-system-architecture.md)
- **Complete Lifecycle & 5 Traced Scenarios:** [`02-complete-request-lifecycle.md`](docs/developer-guide/02-complete-request-lifecycle.md)
- **Backend, Gemini, Intent & Agent:** [`03-backend-code-tour.md`](docs/developer-guide/03-backend-code-tour.md) · [`04-llm-and-gemini.md`](docs/developer-guide/04-llm-and-gemini.md) · [`05-intent-detection.md`](docs/developer-guide/05-intent-detection.md) · [`06-custom-agent-architecture.md`](docs/developer-guide/06-custom-agent-architecture.md) · [`07-skill-registry-and-selection.md`](docs/developer-guide/07-skill-registry-and-selection.md) · [`08-skill-execution.md`](docs/developer-guide/08-skill-execution.md)
- **MCP, Neon DB & Hybrid RAG:** [`09-mcp-architecture.md`](docs/developer-guide/09-mcp-architecture.md) · [`10-database-mcp.md`](docs/developer-guide/10-database-mcp.md) · [`11-document-mcp.md`](docs/developer-guide/11-document-mcp.md) · [`12-rag-and-retrieval.md`](docs/developer-guide/12-rag-and-retrieval.md)
- **Security, Synthesis, Frontend & API:** [`13-guardrails-and-security.md`](docs/developer-guide/13-guardrails-and-security.md) · [`14-response-synthesis.md`](docs/developer-guide/14-response-synthesis.md) · [`15-frontend-code-tour.md`](docs/developer-guide/15-frontend-code-tour.md) · [`16-api-reference-and-data-flow.md`](docs/developer-guide/16-api-reference-and-data-flow.md)
- **Ops, Tradeoffs, Mentor Prep & 14-Lesson Index:** [`17-configuration-and-dependencies.md`](docs/developer-guide/17-configuration-and-dependencies.md) · [`18-testing-and-debugging.md`](docs/developer-guide/18-testing-and-debugging.md) · [`19-deployment-architecture.md`](docs/developer-guide/19-deployment-architecture.md) · [`20-architecture-decisions-and-tradeoffs.md`](docs/developer-guide/20-architecture-decisions-and-tradeoffs.md) · [`21-known-limitations-and-future-improvements.md`](docs/developer-guide/21-known-limitations-and-future-improvements.md) · [`22-mentor-interview-preparation.md`](docs/developer-guide/22-mentor-interview-preparation.md) · [`23-glossary.md`](docs/developer-guide/23-glossary.md) · [`24-file-navigation-index.md`](docs/developer-guide/24-file-navigation-index.md)

---

## 3. Additional Reference & Operational Docs (`docs/`)

- [System Architecture Reference](docs/architecture.md) | [Request Lifecycle](docs/workflow.md) | [Security & Guardrails](docs/security.md)
- [Report Generation Guide](docs/report-generation.md) | [HTTP API Reference](docs/api_reference.md) | [MCP Reference](docs/mcp_reference.md) | [Deployment Guide](docs/deployment.md)
- [Email Assistant (Mock Provider)](docs/email-assistant.md)
- [Live Mentor Demo Guide](docs/mentor-demo-guide.md) | [Local Docker Demo Runbook](docs/mentor_demo.md) | [Mentor Technical Q&A](docs/mentor_technical_qa.md)
- [Testing Documentation](docs/testing.md) | [Final Acceptance Report](docs/final-acceptance-report.md) | [Production Limitations](docs/production-limitations.md)

---

## 4. Quickstart: Local Development (Windows PowerShell)

```powershell
# --- Backend ---
python -m venv backend\.venv
.\backend\.venv\Scripts\Activate.ps1
pip install -r backend\requirements.txt
Copy-Item backend\.env.example backend\.env
# Edit backend\.env to configure GEMINI_API_KEY (and optional MCP_DATABASE_URL + MCP_ENABLED=true)

cd backend
uvicorn app.main:app --reload

# --- Frontend (separate terminal) ---
cd frontend
npm ci
npm run dev   # http://127.0.0.1:5173 (proxies /api and /health -> 127.0.0.1:8000)
```

---

## 5. Docker Compose Stack (`https://localhost:8443`)

See [`docs/deployment.md`](docs/deployment.md) for prerequisites, environment variables (`NEON_ADMIN_DATABASE_URL` must **never** be placed in runtime `.env` files), and Caddy local root certificate instructions:

```powershell
Copy-Item backend\.env.demo.example backend\.env.demo
# Edit backend\.env.demo: set GEMINI_API_KEY and restricted Neon -pooler MCP_DATABASE_URL

docker compose -f deploy/compose.yml config --quiet
docker compose -f deploy/compose.yml up --build -d --wait
# Access UI & Readiness: https://localhost:8443/ and https://localhost:8443/health/ready
docker compose -f deploy/compose.yml down
```

---

## 6. Verification & Tests

```powershell
# Backend offline unit, guardrail, MCP subprocess & API suites (integration tests deselected by pytest.ini)
cd backend
.\.venv\Scripts\python.exe -m pytest -q

# Live Gemini + Neon integration tests (requires real GEMINI_API_KEY & MCP_DATABASE_URL)
.\.venv\Scripts\python.exe -m pytest -m integration -v

# Frontend TypeScript check, Vitest suite, and Vite build (clear VITE_* shell vars first on Windows)
cd frontend
Remove-Item Env:VITE_API_BASE_URL,Env:VITE_TURNSTILE_SITE_KEY -ErrorAction SilentlyContinue
npm run typecheck; npm test; npm run build
```

---

## 7. Known Limitations

- Public cloud hosting runs on free tiers (`Render Free` 15m sleep / `512 MB` RAM / `--workers 1`, `Neon Free` 5m scale-to-zero, Cloudflare Pages Free, Gemini Free quotas) using **exclusively synthetic demonstration data** (`is_synthetic: true`).
- Per-IP (`10` RPM, burst `4`), global (`3` RPM rolling / `100` UTC-day), and `LLMService` (`12` gen / `20` embed RPM) counters live strictly in process memory and reset on container restart.
- `APISkill` (`api_server`) is disabled (`MCP_API_ENABLED=false`), and per-user enterprise SSO/RBAC is deferred cleanly to `app.state.execution_context_resolver`. See [`docs/production-limitations.md`](docs/production-limitations.md) and [`docs/developer-guide/21-known-limitations-and-future-improvements.md`](docs/developer-guide/21-known-limitations-and-future-improvements.md).
