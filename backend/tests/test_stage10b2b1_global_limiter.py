"""Stage 10B-2B-1 tests: GlobalQuotaLimiter rolling 60s window, UTC daily cap, and Turnstile ordering."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from app.api.abuse_protection import GlobalQuotaLimiter
from app.config import Settings
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.main import create_app
from tests.test_agent_orchestrator import ScriptedLLMProvider


def test_global_limiter_strict_rolling_window_and_memory_bounds() -> None:
    clock = {"mono": 1000.0}
    utc_clock = {"dt": datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)}

    limiter = GlobalQuotaLimiter(
        max_requests_per_minute=3,
        daily_request_limit=100,
        monotonic_fn=lambda: clock["mono"],
        utc_now_fn=lambda: utc_clock["dt"],
    )

    async def _run() -> None:
        # 3 requests at t=1000, t=1010, t=1020 succeed
        for t in (1000.0, 1010.0, 1020.0):
            clock["mono"] = t
            allowed, retry = await limiter.check_and_consume()
            assert (allowed, retry) == (True, 0)

        # At t=1059.5, all 3 timestamps are still within trailing 60s -> blocked with Retry-After=1
        clock["mono"] = 1059.5
        allowed, retry = await limiter.check_and_consume()
        assert allowed is False
        assert retry == 1

        # At exact trailing boundary t=1060.0 (1000.0 expired), 1 slot opens cleanly
        clock["mono"] = 1060.0
        allowed, retry = await limiter.check_and_consume()
        assert (allowed, retry) == (True, 0)

        # Immediately after at t=1060.5, active trailing 60s timestamps are [1010, 1020, 1060] -> blocked (~10s)
        clock["mono"] = 1060.5
        allowed, retry = await limiter.check_and_consume()
        assert allowed is False
        assert retry == 10

        # Memory bound & privacy checks: window stores at most max_rpm floats, zero strings/PII/IPs
        assert len(limiter._window) <= 3  # noqa: SLF001
        assert all(isinstance(ts, float) for ts in limiter._window)  # noqa: SLF001

    asyncio.run(_run())


def test_global_limiter_utc_midnight_reset_and_concurrent_safety() -> None:
    clock = {"mono": 100.0}
    utc_clock = {"dt": datetime(2026, 12, 7, 23, 59, 40, tzinfo=timezone.utc)}

    limiter = GlobalQuotaLimiter(
        max_requests_per_minute=10,
        daily_request_limit=3,
        monotonic_fn=lambda: clock["mono"],
        utc_now_fn=lambda: utc_clock["dt"],
    )

    async def _run() -> None:
        # 6 concurrent callers against daily_limit=3 -> strictly 3 pass and 3 fail safely
        results = await asyncio.gather(*(limiter.check_and_consume() for _ in range(6)))
        successes = [r for r in results if r[0] is True]
        rejections = [r for r in results if r[0] is False]
        assert len(successes) == 3
        assert len(rejections) == 3
        assert all(retry >= 1 for _, retry in rejections)

        # Advancing past UTC midnight resets best-effort daily budget cleanly
        clock["mono"] = 200.0
        utc_clock["dt"] = datetime(2026, 12, 8, 0, 0, 1, tzinfo=timezone.utc)
        allowed, retry = await limiter.check_and_consume()
        assert (allowed, retry) == (True, 0)

    asyncio.run(_run())


def test_turnstile_rejection_preserves_global_budget_and_single_token_per_multi_skill_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
            entities=IntentEntities(
                employee_name="Rohit Sharma",
                policy_topic="project allocation policy",
            ),
            confidence=0.95,
            is_supported=True,
            classification_summary="Compare projects against policy",
        ),
        synthesis_text="Rohit Sharma holds PRJ-201 (pending) and PRJ-202 (active) within policy limits.",
    )
    monkeypatch.setattr("app.main.create_llm_provider", lambda _settings: scripted)

    def _turnstile_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        if body.get("response") == "bad-remote-tok":
            return httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})
        return httpx.Response(200, json={"success": True, "hostname": "demo-ui.pages.dev", "action": "chat_query"})

    def _build_app() -> Any:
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
            rate_limit_enabled=True,
            rate_limit_requests_per_minute=20,
            rate_limit_burst=20,
            global_rate_limit_enabled=True,
            global_rate_limit_rpm=3,
            global_daily_request_limit=100,
        )
        application = create_app(settings=settings)
        application.state.turnstile_http_transport = httpx.MockTransport(_turnstile_handler)
        return application

    app = _build_app()
    with TestClient(app) as client:
        # 1. Missing and invalid Turnstile tokens fail 403 WITHOUT consuming global budget or calling LLM
        for bad_headers in ({}, {"X-Turnstile-Token": "bad-remote-tok"}):
            resp_bad = client.post(
                "/api/v1/agent/chat",
                headers=bad_headers,
                json={"query": "Compare Rohit Sharma's projects against the project allocation policy"},
            )
            assert resp_bad.status_code == 403
        assert scripted.requests == []
        assert app.state.global_rate_limiter._daily_count == 0  # noqa: SLF001

        # 2. First valid multi-skill request runs database + document + business (3 skills) yet consumes ONLY 1 global token
        resp_1 = client.post(
            "/api/v1/agent/chat",
            headers={"X-Turnstile-Token": "valid-tok-1"},
            json={"query": "Compare Rohit Sharma's projects against the project allocation policy"},
        )
        assert resp_1.status_code == 200
        assert resp_1.json()["selected_skills"] == ["database", "document", "business"]
        assert app.state.global_rate_limiter._daily_count == 1  # noqa: SLF001

        # 3. Remaining 2 global RPM slots succeed (different spoofed XFF headers still share global ceiling)
        for idx in (2, 3):
            r_ok = client.post(
                "/api/v1/agent/chat",
                headers={
                    "X-Turnstile-Token": f"valid-tok-{idx}",
                    "X-Forwarded-For": f"198.51.100.{idx}",
                },
                json={"query": "Compare Rohit Sharma's projects against the project allocation policy"},
            )
            assert r_ok.status_code == 200

        llm_calls_after_3 = len(scripted.requests)
        assert app.state.global_rate_limiter._daily_count == 3  # noqa: SLF001

        # 4. 4th request hits global 3 RPM cap -> 429 + Retry-After before guardrails/semaphores/Gemini, no quota numbers leaked
        r_over = client.post(
            "/api/v1/agent/chat",
            headers={"X-Turnstile-Token": "valid-tok-4", "X-Forwarded-For": "203.0.113.99"},
            json={"query": "Compare Rohit Sharma's projects against the project allocation policy"},
        )
        assert r_over.status_code == 429
        assert int(r_over.headers["Retry-After"]) >= 1
        assert "3" not in r_over.json()["detail"]
        assert "100" not in r_over.json()["detail"]
        assert len(scripted.requests) == llm_calls_after_3

    # 5. Fresh process/app instance resets per-process counters cleanly (Render sleep/restart semantics)
    app_restarted = _build_app()
    with TestClient(app_restarted) as restarted_client:
        assert app_restarted.state.global_rate_limiter._daily_count == 0  # noqa: SLF001
        r_after_restart = restarted_client.post(
            "/api/v1/agent/chat",
            headers={"X-Turnstile-Token": "valid-after-restart"},
            json={"query": "Compare Rohit Sharma's projects against the project allocation policy"},
        )
        assert r_after_restart.status_code == 200


def test_turnstile_siteverify_concurrency_bound_fails_closed_before_global_budget(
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

    release_first = asyncio.Event()
    entered_first = asyncio.Event()

    class _BlockingSiteverifyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            entered_first.set()
            await release_first.wait()
            return httpx.Response(200, json={"success": True, "hostname": "demo-ui.pages.dev", "action": "chat_query"})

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
        turnstile_max_concurrent_verifications=1,
        global_rate_limit_enabled=True,
        global_rate_limit_rpm=3,
        global_daily_request_limit=100,
    )
    app = create_app(settings=settings)
    app.state.turnstile_http_transport = _BlockingSiteverifyTransport()

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                timeout=10.0,
            ) as ac:
                t1 = asyncio.create_task(
                    ac.post(
                        "/api/v1/agent/chat",
                        headers={"X-Turnstile-Token": "tok-slow-1"},
                        json={"query": "Show Rohit Sharma"},
                    )
                )
                await entered_first.wait()

                # Second concurrent caller hits Siteverify concurrency bound (0.25s) -> 503 before global quota
                r2 = await ac.post(
                    "/api/v1/agent/chat",
                    headers={"X-Turnstile-Token": "tok-slow-2"},
                    json={"query": "Show Rohit Sharma"},
                )
                assert r2.status_code == 503
                assert r2.headers.get("Retry-After") == "2"

                release_first.set()
                r1 = await t1
                assert r1.status_code == 200
                # Strictly 1 global token spent (r2 rejected before GlobalQuotaLimiter)
                assert app.state.global_rate_limiter._daily_count == 1  # noqa: SLF001

    asyncio.run(_run())


def test_render_template_contains_stage10b2b1_global_limiter_defaults() -> None:
    root = Path(__file__).resolve().parents[2]
    tpl = (root / "backend" / ".env.render.example").read_text(encoding="utf-8")
    assert "TURNSTILE_MAX_CONCURRENT_VERIFICATIONS=8" in tpl
    assert "GLOBAL_RATE_LIMIT_ENABLED=true" in tpl
    assert "GLOBAL_RATE_LIMIT_RPM=3" in tpl
    assert "GLOBAL_DAILY_REQUEST_LIMIT=100" in tpl
