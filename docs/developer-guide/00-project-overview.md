# 00 — Project Overview

> **Project:** Intent-Based AI Chatbot with MCP  
> **Audience:** Developers who know basic Python and web development and want to understand how this production-style AI agent and MCP application works end-to-end.  
> **Live Public Demo:** Frontend at `https://intent-mcp-chatbot.pages.dev`, Backend at `https://intent-mcp-chatbot-api.onrender.com`, Database on Neon (`demo-public`), Repository at `https://github.com/rohithagarwal/intent-mcp-chatbot`.

---

## 1. What Problem Does This Project Solve?

Imagine an internal company assistant that answers questions like:

- *"List all projects and their status"*
- *"Search the company leave policy for annual leave rules"*
- *"Compare Rohit Sharma's projects against the project allocation policy"*

A naive AI chatbot either:
1. Sends your question straight to a Large Language Model (LLM) with **no access to company data** (causing hallucinations), OR
2. Gives an autonomous LLM raw database credentials and open tool-calling loops (creating **prompt-injection, SQL injection, over-privileging, cost, and non-determinism risks**).

This project solves that problem by separating **language understanding/summarization** (done by Google Gemini) from **control flow, permissions, and data access** (done deterministically by Python code and isolated Model Context Protocol servers).

---

## 2. High-Level Mental Model (5 Core Ideas)

1. **The LLM never touches the database or executes arbitrary code.** Gemini only does two bounded jobs: (a) classify the user's question into a fixed JSON structure (`IntentDetector`), and (b) turn already-retrieved, sanitized JSON facts into readable prose (`SkillBasedAgent`), plus generating query vectors (`DocumentQueryEmbedder`).
2. **Python owns the control flow (Custom Skill-Based Agent).** Deterministic code (`IntentValidator`, `SkillSelector`, `validate_and_order_execution_plan`, `SkillExecutor`) validates parameters, chooses which skills to run, builds a directed acyclic graph (DAG), checks permissions, and runs steps in order.
3. **All external data flows through MCP over stdio.** `database_server`, `document_server`, and optional `api_server` run as isolated child OS processes (`python -m app.mcp.servers.<name>`). The backend talks to them over JSON-RPC standard input/output streams via `MCPClientManager` and an explicit read-only tool allowlist (`MCPToolAllowlist`).
4. **Defense-in-depth at every boundary.** `GuardrailsService` screens user input *before* Gemini sees it, sanitizes retrieved tool outputs *before* downstream skill binding and synthesis, caps retrieved payloads (`24,000` chars), and checks the final answer for hallucinated IDs, fake citations, prompt leaks, PII, or secrets (`OutputGrounder`). If Gemini fails or cheats, a deterministic fallback answer is emitted without hallucinating.
5. **Stateless per query & single-worker public demo.** The backend holds zero server-side chat history (`AgentChatRequest` accepts strictly `{"query": "..."}`), runs as 1 Uvicorn worker (`--workers 1`), and protects the ₹0 free-tier deployment with Cloudflare Turnstile, per-IP limits, and a rolling global quota (`3` requests/min, `100`/UTC day).

---

## 3. Tech Stack at a Glance

| Layer | Technology / Package | File / Location |
|---|---|---|
| **Frontend UI** | React `18.3.1`, TypeScript `5.7.3`, Vite `6.2.0`, Zod `4.6.7` | [`frontend/src/`](../../frontend/src) |
| **Backend Web Framework** | FastAPI `0.165.1`, Uvicorn `0.55.0`, Pydantic `2.14.4`, `pydantic-settings 2.16.4` | [`backend/app/`](../../backend/app) |
| **LLM & Embeddings** | `google-genai 1.75.0` (`gemini-3.5-flash-lite`, `gemini-embedding-001` `1536`-dim, `vertexai=False`) | [`backend/app/llm/`](../../backend/app/llm) |
| **MCP Runtime** | Official `mcp 2.3.0` Python SDK over `stdio` JSON-RPC | [`backend/app/mcp/`](../../backend/app/mcp) |
| **Database & Vector Search** | Neon PostgreSQL + `pgvector 0.4.2`, `psycopg 3.3.9`, `psycopg-pool 3.3.3` | [`backend/db/`](../../backend/db), [`backend/app/retrieval/`](../../backend/app/retrieval) |
| **Document Parsing** | `pypdf 6.21.4` (PDF), `python-docx 1.2.0` (DOCX), stdlib Markdown/TXT/JSON | [`backend/app/retrieval/extractors.py`](../../backend/app/retrieval/extractors.py) |
| **Outbound HTTP (API MCP + Turnstile)** | `httpx 0.29.0`, `httpcore 1.0.9` | [`backend/app/mcp/servers/api_server.py`](../../backend/app/mcp/servers/api_server.py), [`backend/app/api/abuse_protection.py`](../../backend/app/api/abuse_protection.py) |
| **Testing** | Backend `pytest 8.4.2`, Frontend `vitest 5.1.2` + `@testing-library/react 16.2.0` + `jsdom` | [`backend/tests/`](../../backend/tests), [`frontend/src/`](../../frontend/src) |
| **Local / Cloud Hosting** | Local Docker Compose + Caddy `2.9-alpine` + Nginx `1.27-alpine`; Public Cloudflare Pages + Render Free Docker | [`deploy/`](../../deploy), [`backend/Dockerfile`](../../backend/Dockerfile), [`frontend/Dockerfile`](../../frontend/Dockerfile) |

---

## 4. What the Application Supports Today

### Canonical Intents (`IntentName` in `backend/app/intent/schemas.py`)
1. `get_employee_details` -> `DatabaseSkill` -> `database_server:db_get_employee_details`
2. `get_projects` -> `DatabaseSkill` -> `database_server:db_get_projects`
3. `get_tasks` -> `DatabaseSkill` -> `database_server:db_get_tasks`
4. `get_department_info` -> `DatabaseSkill` -> `database_server:db_get_department_info`
5. `search_documents` -> `DocumentSkill` -> `document_server:doc_search_documents`
6. `compare_projects_with_policy` -> Multi-skill DAG (`database` + `document` -> `business`)
7. `get_customer_activity` -> `APISkill` -> `api_server:api_get_customer_activity` *(disabled in public demo: `MCP_API_ENABLED=false`, `SKILLS_DISABLED=["api"]`)*
8. `general_conversation` -> Direct LLM conversational answer (`0` skills executed)
9. `ambiguous` -> Short-circuits with a clarification question (`status="clarification_required"`)
10. `unsupported` -> Refuses out-of-scope requests safely (`status="unsupported"`)

### Synthetic Demonstration Dataset (`is_synthetic = true`)
- **Database (`backend/db/schema_and_seed.sql`):** `3` departments (`AI Engineering`, `Platform Engineering`, `Enterprise Operations`), `3` employees (`EMP-101` Rohit Sharma, `EMP-102` John Carter, `EMP-103` Ananya Rao), `4` projects (`PRJ-201`–`PRJ-204`), `3` tasks (`TSK-301`–`TSK-303`).
- **Policy Documents (`backend/data/documents/`):**
  - `Synthetic_Company_Leave_Policy.md` (`18` days annual leave after 90-day probation; `10` days sick/wellness leave)
  - `Synthetic_Project_Allocation_Policy.md` (`at most 2` concurrent active or pending projects; `no more than 1` pending project; cross-department reassignment rules)

---

## 5. How to Use This Developer Guide

| Track | Read These Chapters in Order | Time |
|---|---|---|
| **Big Picture & Request Flow** | `00` -> `01` -> `02` -> `03` | ~25 min |
| **AI, Intent & Custom Agent Core** | `04` -> `05` -> `06` -> `07` -> `08` | ~40 min |
| **MCP & Data Layer (DB + RAG)** | `09` -> `10` -> `11` -> `12` | ~35 min |
| **Security, Synthesis & Frontend** | `13` -> `14` -> `15` -> `16` | ~35 min |
| **Operations, Mentor Prep & Reference** | `17` -> `18` -> `19` -> `20` -> `21` -> `22` -> `23` -> `24` | ~45 min |

For a guided, hands-on study plan with exact file line ranges, comprehension questions, and exercises, jump to the **14-Lesson Reading Curriculum** in [24-file-navigation-index.md](24-file-navigation-index.md).
