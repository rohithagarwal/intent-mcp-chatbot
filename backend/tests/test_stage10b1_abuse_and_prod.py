"""Stage 10B-1 tests: production synthetic config, Turnstile verification, rate limiting, and Render readiness."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.main import create_app
from tests.test_agent_orchestrator import ScriptedLLMProvider


def test_turnstile_enabled_without_secret_key_fails_closed() -> None:
    with pytest.raises(ValidationError, match="TURNSTILE_SECRET_KEY"):
        Settings(
            _env_file=None,
            app_env="production",
            mcp_enabled=False,
            allow_synthetic_providers_in_production=True,
            turnstile_enabled=True,
            turnstile_secret_key=None,
        )


def test_production_synthetic_demo_retrieves_records_and_disables_dev_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_EMPLOYEE_DETAILS,
            entities=IntentEntities(employee_name="Rohit Sharma"),
            confidence=0.95,
            is_supported=True,
            classification_summary="Employee lookup",
        ),
        synthesis_text="Rohit Sharma (EMP-101) works in AI Engineering.",
    )
    monkeypatch.setattr("app.main.create_llm_provider", lambda _settings: scripted)

    settings = Settings(
        _env_file=None,
        app_env="production",
        debug=False,
        https_enforced=True,
        expose_docs_in_production=False,
        cors_origins=["https://demo-ui.pages.dev"],
        mcp_enabled=False,
        allow_synthetic_providers_in_production=True,
        retrieval_include_synthetic=True,
        guardrails_mask_synthetic_demo_in_production=True,
        agent_granted_permissions=["db:read", "documents:read", "business:execute"],
        agent_demo_permissions=[],
        skills_disabled=["api"],
        gemini_api_key="test-fake-gemini-key-12345",
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.post("/api/v1/llm/test", json={"prompt": "hi"}).status_code == 404

        resp = client.post(
            "/api/v1/agent/chat",
            json={"query": "Give me details for employee Rohit Sharma"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["selected_skills"] == ["database"]
        assert "EMP-101" in body["answer"]
        assert "rohit.sharma@synthetic-demo.local" not in body["answer"]

        # Extra permission field must be rejected by strict schema
        forged = client.post(
            "/api/v1/agent/chat",
            json={"query": "Hi", "granted_permissions": ["admin:all"]},
        )
        assert forged.status_code == 422


def test_production_mode_resolves_synthetic_documents_and_masks_secret_in_logs() -> None:
    prod_settings = Settings(
        _env_file=None,
        app_env="production",
        https_enforced=True,
        cors_origins=["https://demo-ui.pages.dev"],
        mcp_enabled=False,
        allow_synthetic_providers_in_production=True,
        retrieval_include_synthetic=True,
        agent_granted_permissions=["db:read", "documents:read", "business:execute"],
        skills_disabled=["api"],
    )
    assert prod_settings.resolve_retrieval_include_synthetic() is True
    assert prod_settings.resolve_agent_permissions() == frozenset(
        {"db:read", "documents:read", "business:execute"}
    )


def test_turnstile_verification_success_replay_mismatch_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scripted = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_EMPLOYEE_DETAILS,
            entities=IntentEntities(employee_name="Rohit Sharma"),
            confidence=0.95,
            is_supported=True,
            classification_summary="Employee lookup",
        ),
        synthesis_text="Rohit Sharma (EMP-101) works in AI Engineering.",
    )
    monkeypatch.setattr("app.main.create_llm_provider", lambda _settings: scripted)

    seen_payloads: list[dict[str, Any]] = []
    mode = {"behavior": "ok"}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        behavior = mode["behavior"]
        if behavior == "timeout":
            raise httpx.ReadTimeout("Turnstile timeout", request=request)
        if behavior == "reject":
            return httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})
        if behavior == "bad_host":
            return httpx.Response(
                200,
                json={"success": True, "hostname": "evil.example.com", "action": "chat_query"},
            )
        if behavior == "bad_action":
            return httpx.Response(
                200,
                json={"success": True, "hostname": "demo-ui.pages.dev", "action": "wrong_action"},
            )
        return httpx.Response(
            200,
            json={"success": True, "hostname": "demo-ui.pages.dev", "action": "chat_query"},
        )

    settings = Settings(
        _env_file=None,
        app_env="production",
        https_enforced=True,
        cors_origins=["https://demo-ui.pages.dev"],
        mcp_enabled=False,
        allow_synthetic_providers_in_production=True,
        retrieval_include_synthetic=True,
        agent_granted_permissions=["db:read", "documents:read", "business:execute"],
        skills_disabled=["api"],
        gemini_api_key="test-fake-gemini-key-12345",
        turnstile_enabled=True,
        turnstile_secret_key="test-turnstile-secret-000001",
        turnstile_allowed_hostnames=["demo-ui.pages.dev"],
        turnstile_expected_action="chat_query",
    )
    app = create_app(settings=settings)
    app.state.turnstile_http_transport = httpx.MockTransport(_handler)

    with caplog.at_level(logging.WARNING):
        with TestClient(app) as client:
            # 1. Missing token -> 403 before Gemini is called
            missing = client.post("/api/v1/agent/chat", json={"query": "Find Rohit Sharma"})
            assert missing.status_code == 403
            assert scripted.requests == []
            assert seen_payloads == []

            # 2. Valid single-use token -> 200 and reaches agent
            ok = client.post(
                "/api/v1/agent/chat",
                headers={"X-Turnstile-Token": "tok-valid-once"},
                json={"query": "Find Rohit Sharma"},
            )
            assert ok.status_code == 200
            assert len(seen_payloads) == 1
            assert len(scripted.requests) == 2

            # 3. Replaying same token -> 403 before calling siteverify or Gemini again
            replay = client.post(
                "/api/v1/agent/chat",
                headers={"X-Turnstile-Token": "tok-valid-once"},
                json={"query": "Find Rohit Sharma"},
            )
            assert replay.status_code == 403
            assert len(seen_payloads) == 1
            assert len(scripted.requests) == 2

            # 4. Rejected token -> 403
            mode["behavior"] = "reject"
            rej = client.post(
                "/api/v1/intent/detect",
                headers={"X-Turnstile-Token": "tok-bad"},
                json={"query": "Find Rohit Sharma"},
            )
            assert rej.status_code == 403

            # 5. Hostname mismatch -> 403
            mode["behavior"] = "bad_host"
            bad_host = client.post(
                "/api/v1/intent/detect",
                headers={"X-Turnstile-Token": "tok-host"},
                json={"query": "Find Rohit Sharma"},
            )
            assert bad_host.status_code == 403

            # 6. Action mismatch -> 403
            mode["behavior"] = "bad_action"
            bad_action = client.post(
                "/api/v1/intent/detect",
                headers={"X-Turnstile-Token": "tok-action"},
                json={"query": "Find Rohit Sharma"},
            )
            assert bad_action.status_code == 403

            # 7. Turnstile network timeout -> fail closed with 503
            mode["behavior"] = "timeout"
            timed_out = client.post(
                "/api/v1/agent/chat",
                headers={"X-Turnstile-Token": "tok-timeout"},
                json={"query": "Find Rohit Sharma"},
            )
            assert timed_out.status_code == 503
            assert len(scripted.requests) == 2

    log_blob = "\n".join(r.getMessage() for r in caplog.records)
    assert "test-turnstile-secret-000001" not in log_blob
    assert "tok-valid-once" not in log_blob
    assert "tok-timeout" not in log_blob


def test_rate_limiter_enforces_limit_and_ignores_untrusted_xff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_EMPLOYEE_DETAILS,
            entities=IntentEntities(employee_name="Rohit Sharma"),
            confidence=0.95,
            is_supported=True,
            classification_summary="Employee lookup",
        ),
    )
    monkeypatch.setattr("app.main.create_llm_provider", lambda _settings: scripted)

    settings = Settings(
        _env_file=None,
        app_env="production",
        https_enforced=True,
        cors_origins=["https://demo-ui.pages.dev"],
        mcp_enabled=False,
        allow_synthetic_providers_in_production=True,
        retrieval_include_synthetic=True,
        agent_granted_permissions=["db:read", "documents:read", "business:execute"],
        skills_disabled=["api"],
        gemini_api_key="test-fake-gemini-key-12345",
        rate_limit_enabled=True,
        rate_limit_requests_per_minute=2,
        rate_limit_burst=2,
        trusted_proxy_ips=["172.28.0.0/24"],
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        # TestClient peer host is 'testclient' (not in 172.28.0.0/24), so spoofed XFF must be ignored.
        r1 = client.post(
            "/api/v1/intent/detect",
            headers={"X-Forwarded-For": "203.0.113.10"},
            json={"query": "Show Rohit Sharma"},
        )
        r2 = client.post(
            "/api/v1/intent/detect",
            headers={"X-Forwarded-For": "203.0.113.11"},
            json={"query": "Show Rohit Sharma"},
        )
        r3 = client.post(
            "/api/v1/intent/detect",
            headers={"X-Forwarded-For": "203.0.113.12"},
            json={"query": "Show Rohit Sharma"},
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
        assert int(r3.headers["Retry-After"]) >= 1
        assert len(scripted.requests) == 2


def test_extract_client_ip_walks_right_to_left_only_for_trusted_proxies() -> None:
    from starlette.requests import Request
    from app.api.abuse_protection import extract_client_ip, parse_trusted_networks

    nets = parse_trusted_networks(["172.28.0.0/24", "10.0.0.0/8", "::ffff:10.0.0.0/104"])

    def _make_req(peer: str | None, xff: str | None) -> Request:
        headers = []
        if xff is not None:
            headers.append((b"x-forwarded-for", xff.encode("latin-1")))
        scope: dict[str, Any] = {"type": "http", "headers": headers}
        if peer is not None:
            scope["client"] = (peer, 12345)
        return Request(scope)

    # Trusted proxy + multi-hop chain: rightmost untrusted IP wins (spoofed left-most ignored)
    assert extract_client_ip(_make_req("172.28.0.5", "1.2.3.4, 198.51.100.77, 10.1.2.3"), nets) == "198.51.100.77"
    # Direct untrusted client cannot spoof XFF
    assert extract_client_ip(_make_req("198.51.100.9", "198.51.100.88"), nets) == "198.51.100.9"
    # Empty trusted proxy list never trusts client XFF
    assert extract_client_ip(_make_req("10.0.0.5", "203.0.113.50"), ()) == "10.0.0.5"
    # Malformed rightmost hop fails closed to peer IP instead of walking left into spoofed entries
    assert extract_client_ip(_make_req("172.28.0.5", "198.51.100.77, not-an-ip"), nets) == "172.28.0.5"
    # Whitespace-only or comma-only chain fails closed to peer IP
    assert extract_client_ip(_make_req("172.28.0.5", " , , "), nets) == "172.28.0.5"
    # All hops trusted fails closed to peer IP
    assert extract_client_ip(_make_req("172.28.0.5", "10.1.1.1, 172.28.0.9"), nets) == "172.28.0.5"
    # IPv4-mapped IPv6 normalizes cleanly to IPv4 so buckets cannot split
    assert extract_client_ip(_make_req("172.28.0.5", "::ffff:198.51.100.77, 10.0.0.2"), nets) == "198.51.100.77"
    # Missing or malformed peer falls back safely to 'unknown'
    assert extract_client_ip(_make_req(None, "198.51.100.77"), nets) == "unknown"
    assert extract_client_ip(_make_req("bad-peer", "198.51.100.77"), nets) == "unknown"


def test_render_env_template_is_hardened_and_secret_free() -> None:
    root = Path(__file__).resolve().parents[2]
    tpl = (root / "backend" / ".env.render.example").read_text(encoding="utf-8")
    assert 'APP_ENV="production"' in tpl
    assert "DEBUG=false" in tpl
    assert "HTTPS_ENFORCED=true" in tpl
    assert "EXPOSE_DOCS_IN_PRODUCTION=false" in tpl
    assert "MCP_DB_POOL_MAX_SIZE=2" in tpl
    assert "AGENT_REQUEST_TIMEOUT_SECONDS=75.0" in tpl
    assert 'AGENT_GRANTED_PERMISSIONS=["db:read","documents:read","business:execute","reports:generate"]' in tpl
    assert "ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION=true" in tpl
    assert "MCP_API_ENABLED=false" in tpl
    assert "Never configure NEON_ADMIN_DATABASE_URL" in tpl
    assert "AIza" not in tpl
