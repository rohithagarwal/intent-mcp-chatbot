# syntax=docker/dockerfile:1

# --- Builder stage: install exact pinned runtime dependencies into isolated venv ---
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY backend/requirements-prod.txt /build/requirements-prod.txt
RUN pip install --no-cache-dir -r /build/requirements-prod.txt

# --- Runtime stage: minimal non-root image running FastAPI + stdio MCP subprocesses ---
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    MCP_DOCS_ROOT_DIR="/app/data/documents"

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appuser backend/app /app/app
COPY --chown=appuser:appuser backend/data/documents /app/data/documents
COPY --chown=appuser:appuser backend/data/synthetic /app/data/synthetic

# Keep application code and bundled read-only synthetic corpus immutable at runtime.
# Local Compose mounts ../backend/data/documents over /app/data/documents:ro cleanly.
RUN chown -R appuser:appuser /app/app /app/data \
    && chmod -R a-w /app/app /app/data/documents /app/data/synthetic

USER appuser

EXPOSE 8000
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=15s --timeout=10s --start-period=35s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request, sys; port = os.getenv('PORT', '8000'); sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=5).status == 200 else 1)"]

# Single Uvicorn worker preserves Stage 9B-3B in-process semaphores and single-process MCP actors.
# `exec` ensures Uvicorn runs as PID 1, receives SIGTERM directly, and honors dynamic $PORT.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --timeout-graceful-shutdown 30 --no-server-header"]
