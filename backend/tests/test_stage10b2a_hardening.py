"""Stage 10B-2A tests: production /health/ready protection and intent route disabling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import Settings
from app.main import create_app


class _SpyMCPManager:
    """Stub MCPClientManager verifying unauthenticated /health/ready never probes DB pools."""

    def __init__(self, *, ready: bool = True) -> None:
        self.ready = ready
        self.db_probe_calls = 0

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def check_database_readiness(self) -> str:
        self.db_probe_calls += 1
        return "ok" if self.ready else "unavailable"

    def get_process_health(self) -> dict[str, bool]:
        return {"database_server": self.ready, "document_server": self.ready}

    def get_server_health(self) -> dict[str, bool]:
        return {"database_server": self.ready, "document_server": self.ready}


def _prod_base_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "app_env": "production",
        "debug": False,
        "https_enforced": True,
        "cors_origins": ["https://demo-ui.pages.dev"],
        "mcp_enabled": False,
        "allow_synthetic_providers_in_production": True,
        "retrieval_include_synthetic": True,
        "agent_granted_permissions": ["db:read", "documents:read", "business:execute"],
        "skills_disabled": ["api"],
        "gemini_api_key": None,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_production_readiness_returns_404_when_unconfigured_or_bad_token() -> None:
    spy_mgr = _SpyMCPManager(ready=True)

    # 1. Fail closed even when READINESS_DIAGNOSTIC_TOKEN is unset in production
    app_no_tok = create_app(settings=_prod_base_settings(readiness_diagnostic_token=None))
    with TestClient(app_no_tok) as client:
        app_no_tok.state.mcp_client_manager = spy_mgr
        r_missing_cfg = client.get("/health/ready")
        assert r_missing_cfg.status_code == 404
        assert r_missing_cfg.json() == {"detail": "Not found."}
        assert client.get("/health").status_code == 200

    # 2. Missing or wrong X-Readiness-Token returns identical HTTP 404 and zero topology leaks
    app = create_app(
        settings=_prod_base_settings(
            readiness_diagnostic_token=SecretStr("super-secret-readiness-token-999"),
        )
    )
    with TestClient(app) as client:
        app.state.mcp_client_manager = spy_mgr

        for headers in (
            {},
            {"X-Readiness-Token": ""},
            {"X-Readiness-Token": "super-secret-readiness-token"},
            {"X-Readiness-Token": "wrong-token"},
        ):
            resp = client.get("/health/ready", headers=headers)
            assert resp.status_code == 404
            assert resp.json() == {"detail": "Not found."}
            for hidden in ("database_server", "document_server", "api_server", "guardrails", "skill_registry"):
                assert hidden not in resp.text

        # Unauthenticated requests must never touch DB/MCP probes
        assert spy_mgr.db_probe_calls == 0


def test_production_readiness_allows_authorized_token_for_ready_and_unavailable() -> None:
    app = create_app(
        settings=_prod_base_settings(
            readiness_diagnostic_token=SecretStr("valid-readiness-token-abc"),
        )
    )
    with TestClient(app) as client:
        # Without configured LLM provider, readiness returns detailed 503 when authorized
        r_unavail = client.get(
            "/health/ready",
            headers={"X-Readiness-Token": "valid-readiness-token-abc"},
        )
        assert r_unavail.status_code == 503
        body_unavail = r_unavail.json()
        assert body_unavail["status"] == "not_ready"
        assert body_unavail["checks"]["llm"] == "unavailable"
        assert body_unavail["checks"]["mcp_servers"]["database_server"] == "disabled"

        # When subsystems are healthy, authorized call returns full 200 diagnostics
        app.state.agent = object()
        r_ok = client.get(
            "/health/ready",
            headers={"X-Readiness-Token": "valid-readiness-token-abc"},
        )
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["status"] == "ready"
        assert body_ok["checks"]["llm"] == "ok"


def test_readiness_diagnostic_token_is_registered_for_redaction() -> None:
    app = create_app(
        settings=_prod_base_settings(
            readiness_diagnostic_token=SecretStr("diag-secret-token-xyz-123456"),
        )
    )
    with TestClient(app):
        scanner = app.state.guardrails.secret_scanner
        scan = scanner.scan_text("leaked token diag-secret-token-xyz-123456 in log")
        assert scan.has_secret is True


def test_expose_intent_detect_in_production_flag_controls_route_mount() -> None:
    # 1. Production with EXPOSE_INTENT_DETECT_IN_PRODUCTION=false disables /api/v1/intent/detect
    app_disabled = create_app(
        settings=_prod_base_settings(expose_intent_detect_in_production=False)
    )
    with TestClient(app_disabled) as client:
        r_intent = client.post("/api/v1/intent/detect", json={"query": "Show Rohit Sharma"})
        assert r_intent.status_code == 404
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/agent/skills").status_code == 200

    # 2. Local development keeps both /health/ready and /api/v1/intent/detect available
    app_dev = create_app(
        settings=Settings(
            _env_file=None,
            app_env="development",
            mcp_enabled=False,
            expose_intent_detect_in_production=False,
        )
    )
    with TestClient(app_dev) as client:
        assert client.get("/health/ready").status_code == 503
        assert client.post("/api/v1/intent/detect", json={"query": "hi"}).status_code == 503


def test_render_template_and_frontend_diagnostic_isolation() -> None:
    root = Path(__file__).resolve().parents[2]
    render_tpl = (root / "backend" / ".env.render.example").read_text(encoding="utf-8")
    assert "EXPOSE_INTENT_DETECT_IN_PRODUCTION=false" in render_tpl
    assert 'READINESS_DIAGNOSTIC_TOKEN=""' in render_tpl

    frontend_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in list((root / "frontend" / "src").rglob("*.ts*")) + [root / "frontend" / ".env.pages.example"]
    )
    assert "READINESS_DIAGNOSTIC_TOKEN" not in frontend_text
    assert "X-Readiness-Token" not in frontend_text
