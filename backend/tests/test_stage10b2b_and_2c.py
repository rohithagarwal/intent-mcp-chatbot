"""Stage 10B-2B-2, 10B-2B-3 & 10B-2C consolidated tests.

Covers:
1. Separate rolling 60s operation limiters in LLMService (generation vs embedding).
2. Retry metering (each transient retry consumes an operation attempt).
3. Fail-fast rate-limit behavior (`llm_retry_on_rate_limit=False` invokes provider strictly once).
4. Subprocess propagation (`build_mcp_server_configs` + `document_server.build_document_executor_from_env`).
5. Graceful deterministic synthesis fallback inside `SkillBasedAgent` on operation limit rejection.
6. Final Stage 10B-2C production security audit checklist verification.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agent.orchestrator import SkillBasedAgent
from app.config import Settings
from app.guardrails.service import GuardrailsService
from app.intent.schemas import IntentEntities, IntentName, LLMIntentOutput
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import LLMRateLimitError, LLMTimeoutError
from app.llm.schemas import (
    EMBEDDING_DIMENSIONS,
    EmbeddingRequest,
    EmbeddingResponse,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    LLMUsage,
)
from app.main import create_app
from app.mcp.runtime import build_mcp_server_configs
from app.mcp.servers.document_server import build_document_executor_from_env
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.business_skill import BusinessSkill
from app.skills.database_skill import DatabaseSkill
from app.skills.document_skill import DocumentSkill
from app.skills.providers.synthetic import (
    SyntheticDatabaseDataProvider,
    SyntheticDocumentDataProvider,
)
from app.skills.registry import SkillRegistry
from app.skills.schemas import ExecutionContext


class _DualOpMockProvider(BaseLLMProvider):
    """Programmable provider counting generation, embedding, and token-count invocations."""

    def __init__(self) -> None:
        self.generate_calls = 0
        self.embed_calls = 0
        self.count_calls = 0
        self.generate_outcomes: list[LLMResponse | Exception] = []
        self.embed_outcomes: list[EmbeddingResponse | Exception] = []

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.generate_calls += 1
        if self.generate_outcomes:
            outcome = self.generate_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        if request.response_schema is not None:
            intent_payload = LLMIntentOutput(
                intent=IntentName.SEARCH_DOCUMENTS,
                entities=IntentEntities(search_query="architecture"),
                required_parameters_missing=[],
                requires_clarification=False,
                is_supported=True,
                confidence=0.92,
            )
            return LLMResponse(
                content=intent_payload.model_dump_json(),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                latency_ms=5.0,
            )
        return LLMResponse(
            content="grounded response",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage=LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            latency_ms=5.0,
        )

    async def count_input_tokens(self, texts: list[str], *, model: str | None = None) -> int:
        del texts, model
        self.count_calls += 1
        return 10

    async def embed_texts(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.embed_calls += 1
        if self.embed_outcomes:
            outcome = self.embed_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return EmbeddingResponse(
            embeddings=[[0.1] * EMBEDDING_DIMENSIONS for _ in request.texts],
            provider="gemini",
            model="gemini-embedding-001",
            latency_ms=3.0,
        )


def _noop_sleep(_seconds: float) -> Any:
    async def _coro() -> None:
        return None

    return _coro()


def _make_llm_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "gemini_api_key": SecretStr("test-gemini-placeholder"),
        "llm_operation_limiter_enabled": True,
        "llm_generation_rpm": 2,
        "llm_embedding_rpm": 3,
        "llm_max_retries": 1,
        "llm_retry_on_rate_limit": False,
        "max_concurrent_llm_requests": 3,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_operation_limiters_are_independent_for_generation_and_embedding() -> None:
    clock = {"t": 100.0}
    provider = _DualOpMockProvider()
    service = LLMService(
        provider=provider,
        settings=_make_llm_settings(llm_generation_rpm=2, llm_embedding_rpm=3),
        sleep_fn=lambda _: _noop_sleep(0),
        monotonic_fn=lambda: clock["t"],
    )

    async def _run() -> None:
        msgs = [LLMMessage(role="user", content="hello")]
        await service.generate_text(msgs)
        await service.generate_text(msgs)

        # 3rd generation in trailing 60s fails BEFORE touching provider
        rejected = False
        try:
            await service.generate_text(msgs)
        except LLMRateLimitError as exc:
            rejected = True
            assert exc.retryable is False
            assert exc.retry_after_seconds is not None and exc.retry_after_seconds >= 1
        assert rejected is True
        assert provider.generate_calls == 2

        # Embedding budget (3 RPM) stays completely unconsumed by generation saturation
        await service.embed_texts(["alpha"])
        await service.embed_texts(["beta"])
        await service.embed_texts(["gamma"])
        assert provider.embed_calls == 3

        embed_rejected = False
        try:
            await service.embed_texts(["delta"])
        except LLMRateLimitError as exc:
            embed_rejected = True
            assert exc.retryable is False
        assert embed_rejected is True
        # Token counting runs before limiter for validation, but embed_texts was never called a 4th time
        assert provider.embed_calls == 3

        # Advancing 60s re-opens both budgets independently
        clock["t"] = 160.1
        await service.generate_text(msgs)
        await service.embed_texts(["epsilon"])
        assert provider.generate_calls == 3
        assert provider.embed_calls == 4

    asyncio.run(_run())


def test_transient_retry_consumes_operation_attempt_and_stops_if_window_exhausted() -> None:
    clock = {"t": 500.0}
    provider = _DualOpMockProvider()
    provider.generate_outcomes = [
        LLMTimeoutError("upstream timeout", provider="gemini"),
        LLMResponse(content="recovered", provider="gemini", model="gemini-3.5-flash-lite"),
    ]
    service = LLMService(
        provider=provider,
        settings=_make_llm_settings(llm_generation_rpm=2, llm_max_retries=1),
        sleep_fn=lambda _: _noop_sleep(0),
        monotonic_fn=lambda: clock["t"],
    )

    async def _run() -> None:
        msgs = [LLMMessage(role="user", content="retry check")]
        resp = await service.generate_text(msgs)
        assert resp.content == "recovered"
        # First attempt + 1 retry used both slots of llm_generation_rpm=2
        assert provider.generate_calls == 2

        # Next request is blocked without hitting provider because retry consumed the 2nd slot
        rejected = False
        try:
            await service.generate_text(msgs)
        except LLMRateLimitError:
            rejected = True
        assert rejected is True
        assert provider.generate_calls == 2

        # Now test retry blocked mid-operation when only 1 slot remains before transient error
        clock["t"] = 600.0
        provider2 = _DualOpMockProvider()
        provider2.generate_outcomes = [
            LLMResponse(content="ok-1", provider="gemini", model="gemini-3.5-flash-lite"),
            LLMTimeoutError("transient-2", provider="gemini"),
            LLMResponse(content="should-never-run", provider="gemini", model="gemini-3.5-flash-lite"),
        ]
        service2 = LLMService(
            provider=provider2,
            settings=_make_llm_settings(llm_generation_rpm=2, llm_max_retries=1),
            sleep_fn=lambda _: _noop_sleep(0),
            monotonic_fn=lambda: clock["t"],
        )
        await service2.generate_text(msgs)  # consumes slot 1/2
        blocked_on_retry = False
        try:
            await service2.generate_text(msgs)  # consumes slot 2/2, then retry blocked before provider
        except LLMRateLimitError:
            blocked_on_retry = True
        assert blocked_on_retry is True
        assert provider2.generate_calls == 2  # Never attempted 3rd provider call

    asyncio.run(_run())


def test_rate_limit_error_does_not_retry_when_retry_on_rate_limit_disabled() -> None:
    provider = _DualOpMockProvider()
    provider.generate_outcomes = [
        LLMRateLimitError("RESOURCE_EXHAUSTED 429", provider="gemini", retry_after_seconds=12),
        LLMResponse(content="should-not-retry", provider="gemini", model="gemini-3.5-flash-lite"),
    ]
    provider.embed_outcomes = [
        LLMRateLimitError("RESOURCE_EXHAUSTED 429 embed", provider="gemini", retry_after_seconds=9),
        EmbeddingResponse(
            embeddings=[[0.2] * EMBEDDING_DIMENSIONS],
            provider="gemini",
            model="gemini-embedding-001",
        ),
    ]
    service = LLMService(
        provider=provider,
        settings=_make_llm_settings(
            llm_generation_rpm=10,
            llm_embedding_rpm=10,
            llm_max_retries=3,
            llm_retry_on_rate_limit=False,
        ),
        sleep_fn=lambda _: _noop_sleep(0),
    )

    async def _run() -> None:
        gen_failed = False
        try:
            await service.generate_text([LLMMessage(role="user", content="hello")])
        except LLMRateLimitError:
            gen_failed = True
        assert gen_failed is True
        assert provider.generate_calls == 1

        emb_failed = False
        try:
            await service.embed_texts(["query"])
        except LLMRateLimitError:
            emb_failed = True
        assert emb_failed is True
        assert provider.embed_calls == 1

    asyncio.run(_run())


def test_subprocess_config_propagation_and_document_server_limiter_enforcement(
    monkeypatch: Any,
) -> None:
    settings = Settings(
        _env_file=None,
        app_env="production",
        debug=False,
        https_enforced=True,
        cors_origins=["https://demo-ui.pages.dev"],
        mcp_enabled=True,
        mcp_docs_vector_enabled=True,
        mcp_database_url=SecretStr("postgresql://intent_readonly:pass@db.example.neon.tech/neondb?sslmode=require"),
        neon_admin_database_url=SecretStr("postgresql://neondb_owner:adminpass@db.example.neon.tech/neondb"),
        gemini_api_key=SecretStr("test-doc-key"),
        allow_synthetic_providers_in_production=True,
        retrieval_include_synthetic=True,
        agent_granted_permissions=["db:read", "documents:read", "business:execute"],
        skills_disabled=["api"],
        max_concurrent_llm_requests=3,
        llm_max_retries=1,
        llm_retry_on_rate_limit=False,
        llm_operation_limiter_enabled=True,
        llm_generation_rpm=12,
        llm_embedding_rpm=20,
    )

    configs = build_mcp_server_configs(settings)
    by_name = {c.name: c for c in configs}
    assert set(by_name) == {"database_server", "document_server"}
    doc_env = by_name["document_server"].env
    assert doc_env["LLM_MAX_RETRIES"].get_secret_value() == "1"
    assert doc_env["LLM_RETRY_ON_RATE_LIMIT"].get_secret_value() == "false"
    assert doc_env["MAX_CONCURRENT_LLM_REQUESTS"].get_secret_value() == "3"
    assert doc_env["LLM_OPERATION_LIMITER_ENABLED"].get_secret_value() == "true"
    assert doc_env["LLM_EMBEDDING_RPM"].get_secret_value() == "20"
    assert "NEON_ADMIN_DATABASE_URL" not in doc_env
    assert "NEON_ADMIN_DATABASE_URL" not in by_name["database_server"].env

    # Verify document_server parses those env vars into an LLMService enforcing them
    for key in (
        "APP_ENV",
        "MCP_DATABASE_URL",
        "GEMINI_API_KEY",
        "MCP_DOCS_VECTOR_ENABLED",
        "LLM_MAX_RETRIES",
        "LLM_RETRY_ON_RATE_LIMIT",
        "MAX_CONCURRENT_LLM_REQUESTS",
        "LLM_OPERATION_LIMITER_ENABLED",
        "LLM_EMBEDDING_RPM",
        "DOCUMENTS_CORPUS_DIR",
        "ALLOW_SYNTHETIC_PROVIDERS_IN_PRODUCTION",
        "RETRIEVAL_INCLUDE_SYNTHETIC",
    ):
        if key in doc_env:
            monkeypatch.setenv(key, doc_env[key].get_secret_value())
    monkeypatch.setenv("LLM_EMBEDDING_RPM", "1")

    executor = build_document_executor_from_env()
    assert executor._embedder_factory is not None  # noqa: SLF001
    query_embedder = executor._embedder_factory()  # noqa: SLF001
    embed_llm: LLMService = query_embedder._llm_service  # noqa: SLF001
    assert embed_llm._embedding_limiter is not None  # noqa: SLF001
    assert embed_llm._embedding_limiter._max_calls == 1  # noqa: SLF001
    assert embed_llm._retry_on_rate_limit is False  # noqa: SLF001

    async def _verify_subprocess_limiter() -> None:
        mock_provider = _DualOpMockProvider()
        await embed_llm.aclose()
        embed_llm._provider = mock_provider  # noqa: SLF001
        await embed_llm.embed_texts(["probe 1"])
        limited = False
        try:
            await embed_llm.embed_texts(["probe 2"])
        except LLMRateLimitError as exc:
            limited = True
            assert exc.retryable is False
        assert limited is True
        assert mock_provider.embed_calls == 1

    asyncio.run(_verify_subprocess_limiter())


def test_agent_synthesis_degrades_gracefully_on_operation_rate_limit() -> None:
    provider = _DualOpMockProvider()
    settings = _make_llm_settings(
        app_env="production",
        allow_synthetic_providers_in_production=True,
        retrieval_include_synthetic=True,
        llm_operation_limiter_enabled=True,
        llm_generation_rpm=1,  # Allows 1st call (intent detection), rejects 2nd call (synthesis)
        llm_max_retries=1,
    )
    llm_service = LLMService(provider=provider, settings=settings, sleep_fn=lambda _: _noop_sleep(0))
    guardrails = GuardrailsService(settings=settings)
    registry = SkillRegistry()
    registry.register(DatabaseSkill(provider=SyntheticDatabaseDataProvider()))
    registry.register(DocumentSkill(provider=SyntheticDocumentDataProvider()))
    registry.register(BusinessSkill())

    agent = SkillBasedAgent(
        intent_service=IntentService(llm_service=llm_service, settings=settings),
        llm_service=llm_service,
        registry=registry,
        settings=settings,
        guardrails=guardrails,
    )
    ctx = ExecutionContext(
        request_id="req-fallback-limit",
        granted_permissions=frozenset({"db:read", "documents:read", "business:execute"}),
    )

    result = asyncio.run(agent.handle_query("Find architecture documents", ctx))
    assert result.status == "completed"
    assert result.used_synthesis_fallback is True
    assert result.answer.strip() != ""
    # Intent detection hit provider once; synthesis was stopped by local limiter before hitting provider
    assert provider.generate_calls == 1


def test_stage10b2c_production_security_audit_and_templates() -> None:
    root = Path(__file__).resolve().parents[2]
    render_tpl = (root / "backend" / ".env.render.example").read_text(encoding="utf-8")
    for expected_line in (
        "APP_ENV=production",
        "GLOBAL_RATE_LIMIT_ENABLED=true",
        "GLOBAL_RATE_LIMIT_RPM=3",
        "GLOBAL_DAILY_REQUEST_LIMIT=100",
        "MAX_CONCURRENT_LLM_REQUESTS=3",
        "LLM_MAX_RETRIES=1",
        "LLM_RETRY_ON_RATE_LIMIT=false",
        "LLM_OPERATION_LIMITER_ENABLED=true",
        "LLM_GENERATION_RPM=12",
        "LLM_EMBEDDING_RPM=20",
        "EXPOSE_INTENT_DETECT_IN_PRODUCTION=false",
        'READINESS_DIAGNOSTIC_TOKEN=""',
        "MCP_API_BASE_URL=",
    ):
        assert expected_line in render_tpl

    # Confirm production hardening guarantees in running FastAPI app
    app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="production",
            debug=False,
            https_enforced=True,
            cors_origins=["https://intent-mcp-demo.pages.dev"],
            mcp_enabled=False,
            allow_synthetic_providers_in_production=True,
            retrieval_include_synthetic=True,
            skills_disabled=["api"],
            expose_intent_detect_in_production=False,
            readiness_diagnostic_token=SecretStr("audit-token-xyz"),
        )
    )
    with TestClient(app) as client:
        # /health public and free of internal subsystem / MCP leakage
        health = client.get("/health")
        assert health.status_code == 200
        health_body = health.json()
        assert health_body["status"] == "ok"
        assert "database_server" not in health.text
        assert "document_server" not in health.text
        assert "checks" not in health_body

        # /health/ready fails closed with 404 when unauthenticated
        assert client.get("/health/ready").status_code == 404
        assert client.get("/health/ready", headers={"X-Readiness-Token": "wrong"}).status_code == 404

        # OpenAPI / Swagger / Redoc / LLM test / intent detect disabled in production
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/api/v1/llm/test").status_code == 404
        assert client.post("/api/v1/intent/detect", json={"query": "hello"}).status_code == 404

        # CORS restricts to configured origin only
        preflight_ok = client.options(
            "/api/v1/agent/query",
            headers={
                "Origin": "https://intent-mcp-demo.pages.dev",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert preflight_ok.headers.get("access-control-allow-origin") == "https://intent-mcp-demo.pages.dev"

        preflight_bad = client.options(
            "/api/v1/agent/query",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert "access-control-allow-origin" not in preflight_bad.headers
