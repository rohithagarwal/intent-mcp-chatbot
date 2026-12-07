# Backend Service

FastAPI backend for the Intent-Based AI Chatbot with MCP.

## Local Development

```powershell
# Activate virtual environment
.\.venv\Scripts\Activate.ps1

# Install dependencies
pip install -r requirements.txt

# Copy environment template and configure GEMINI_API_KEY locally
Copy-Item .env.example .env

# Run unit & API tests (mocked; excludes live integration tests by default)
pytest -v

# Run live Gemini integration tests (requires GEMINI_API_KEY in .env)
pytest -m integration -v

# Run server (from backend/)
uvicorn app.main:app --reload
```

## Production Hardening Controls (Timeouts, Concurrency & Backpressure)

- **Route concurrency & deadlines:** `POST /api/v1/agent/chat` (`MAX_CONCURRENT_AGENT_REQUESTS=8`, `AGENT_REQUEST_TIMEOUT_SECONDS=120.0`) and `POST /api/v1/intent/detect` (`MAX_CONCURRENT_INTENT_REQUESTS=16`, `INTENT_REQUEST_TIMEOUT_SECONDS=45.0`) use `0.25s` fast-fail semaphore acquisition (`HTTP 503` + `Retry-After: 2`) and outer `asyncio.wait_for` execution deadlines (`HTTP 504`). Note that `asyncio.wait_for` awaits cancellation cleanup of in-flight tasks before returning, so wall time can slightly exceed the nominal deadline during cleanup.
- **Outer vs. inner timeout hierarchy:** `AGENT_REQUEST_TIMEOUT_SECONDS=120.0` sits above single `LLM_TIMEOUT_SECONDS=30.0` (+ retries), `MCP_TOOL_TIMEOUT_SECONDS=20.0` (+ `MCP_STARTUP_TIMEOUT_SECONDS=30.0` reconnect), and `MCP_DB_ACQUIRE_TIMEOUT_SECONDS=10.0` / `MCP_DB_STATEMENT_TIMEOUT_MS=5000` so transient retries complete while cascading multi-step hangs are bounded.
- **LLM & MCP backpressure:** `LLMService` bounds active Gemini generation and embedding requests via `MAX_CONCURRENT_LLM_REQUESTS=12` (released between retries). Each `_MCPServerActor` bounds queued tool calls via `MCP_MAX_PENDING_CALLS_PER_SERVER=32` and surfaces saturation as `HTTP 503` without corrupting healthy subprocesses.

## Containerized Local Deployment (Docker Compose + Caddy)

See [docs/deployment.md](../docs/deployment.md) for full instructions covering `backend/Dockerfile` (non-root single-worker runtime using `requirements-prod.txt`), `frontend/Dockerfile`, `deploy/compose.yml`, and `deploy/caddy/Caddyfile` (`127.0.0.1:8443`). Use `backend/.env.demo.example` as the template for `backend/.env.demo` and never add `NEON_ADMIN_DATABASE_URL` to runtime containers.
