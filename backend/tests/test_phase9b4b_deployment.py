"""Stage 9B-4B static verification tests for Docker, Compose, Caddy, Nginx, and security hygiene."""

from __future__ import annotations

from pathlib import Path
import yaml

_ROOT_DIR = Path(__file__).resolve().parents[2]
_BACKEND_DIR = _ROOT_DIR / "backend"
_FRONTEND_DIR = _ROOT_DIR / "frontend"
_DEPLOY_DIR = _ROOT_DIR / "deploy"


class TestDockerfilesAndIgnoreStatic:
    def test_dockerignore_excludes_secrets_envs_venvs_and_caches(self) -> None:
        dockerignore = (_ROOT_DIR / ".dockerignore").read_text(encoding="utf-8")
        for expected in (".git/", ".env", ".env.*", "**/.env", "**/.env.*", ".neon", "**/.venv/", "**/node_modules/", "backend/tests/"):
            assert expected in dockerignore, f"Missing '{expected}' in .dockerignore"

        gitignore = (_ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
        assert ".env.*" in gitignore
        assert "!.env.demo.example" in gitignore

    def test_backend_dockerfile_is_multistage_nonroot_single_worker_pinned(self) -> None:
        df = (_BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert df.count("FROM python:3.12-slim") == 2
        assert "AS builder" in df
        assert "AS runtime" in df
        assert "requirements-prod.txt" in df
        assert "requirements-dev.txt" not in df
        assert "pytest" not in df
        assert "USER appuser" in df
        assert ".env" not in df
        assert "NEON_ADMIN_DATABASE_URL" not in df
        assert "STOPSIGNAL SIGTERM" in df
        assert "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}" in df
        assert "--workers 1" in df
        assert "--timeout-graceful-shutdown 30" in df
        assert "COPY --chown=appuser:appuser backend/data/documents /app/data/documents" in df
        assert "http://127.0.0.1:{port}/health" in df

    def test_frontend_dockerfile_builds_static_assets_and_serves_unprivileged(self) -> None:
        df = (_FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert "FROM node:22-alpine AS builder" in df
        assert "FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime" in df
        assert "npm ci" in df
        assert "npm run build" in df
        assert "VITE_API_BASE_URL=\"\"" in df
        assert "USER 101" in df
        assert "GEMINI_API_KEY" not in df
        assert "MCP_DATABASE_URL" not in df


class TestComposeAndProxyStatic:
    def test_compose_isolates_backend_mounts_docs_readonly_and_binds_localhost_only(self) -> None:
        compose = yaml.safe_load((_DEPLOY_DIR / "compose.yml").read_text(encoding="utf-8"))
        services = compose["services"]
        assert set(services.keys()) == {"backend", "frontend", "caddy"}

        # Backend must NOT publish host ports or receive NEON_ADMIN_DATABASE_URL
        backend = services["backend"]
        assert "ports" not in backend
        assert backend["stop_signal"] == "SIGTERM"
        assert backend["stop_grace_period"] == "45s"
        assert backend["restart"] == "on-failure:5"
        assert backend["environment"]["HOST"] == "0.0.0.0"
        assert backend["environment"]["MCP_DOCS_ROOT_DIR"] == "/app/data/documents"
        assert backend["environment"]["TRUSTED_PROXY_IPS"] == '["172.28.0.0/24"]'
        assert "NEON_ADMIN_DATABASE_URL" not in backend["environment"]
        docs_vols = backend["volumes"]
        assert any(
            v["target"] == "/app/data/documents" and v["read_only"] is True
            for v in docs_vols
        )
        assert "/health/ready" in " ".join(backend["healthcheck"]["test"])

        # Frontend must NOT publish host ports
        frontend = services["frontend"]
        assert "ports" not in frontend
        assert frontend["restart"] == "on-failure:5"

        # Only Caddy exposes ports, strictly bound to 127.0.0.1
        caddy = services["caddy"]
        assert all(str(p).startswith("127.0.0.1:") for p in caddy["ports"])
        assert caddy["depends_on"]["backend"]["condition"] == "service_healthy"
        assert caddy["depends_on"]["frontend"]["condition"] == "service_healthy"

        # Explicit bridge subnet matches backend TRUSTED_PROXY_IPS
        ipam_subnets = [
            entry["subnet"]
            for entry in compose["networks"]["chatbot_internal"]["ipam"]["config"]
        ]
        assert "172.28.0.0/24" in ipam_subnets

    def test_caddyfile_enforces_timeouts_body_limit_csp_and_local_tls(self) -> None:
        caddyfile = (_DEPLOY_DIR / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        assert "tls internal" in caddyfile
        assert "max_size 32KB" in caddyfile
        assert "response_header_timeout 150s" in caddyfile
        assert "read_timeout 150s" in caddyfile
        assert "flush_interval -1" in caddyfile
        assert "header_up X-Forwarded-Proto https" in caddyfile
        assert "reverse_proxy backend:8000" in caddyfile
        assert "reverse_proxy frontend:8080" in caddyfile
        assert "Content-Security-Policy" in caddyfile
        assert "frame-ancestors 'none'" in caddyfile
        assert "acme" not in caddyfile.lower()

    def test_nginx_and_deployment_docs_exist_and_document_requirements(self) -> None:
        nginx_conf = (_DEPLOY_DIR / "nginx" / "default.conf").read_text(encoding="utf-8")
        assert "listen 8080;" in nginx_conf
        assert "location = /healthz" in nginx_conf
        assert "try_files $uri $uri/ /index.html;" in nginx_conf

        dep_doc = (_ROOT_DIR / "docs" / "deployment.md").read_text(encoding="utf-8")
        assert "NEON_ADMIN_DATABASE_URL" in dep_doc
        assert "https://localhost:8443" in dep_doc
        assert "docker compose -f deploy/compose.yml up --build -d" in dep_doc
