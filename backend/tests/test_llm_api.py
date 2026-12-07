"""API and lifecycle tests for the development-only Phase 2 LLM endpoint."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.llm import get_llm_service
from app.config import Settings
from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMMalformedResponseError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.llm.schemas import LLMResponse, LLMUsage, StructuredLLMResult
from app.main import create_app
from app.models.llm import StructuredSampleOutput


class FakeLLMService:
    """In-memory stub for testing /api/v1/llm/test without network calls."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error

    async def generate_text(self, **_kwargs: Any) -> LLMResponse:
        if self._error is not None:
            raise self._error
        return LLMResponse(
            content="Mocked Gemini answer.",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage=LLMUsage(prompt_tokens=12, completion_tokens=6, total_tokens=18),
            latency_ms=14.5,
            finish_reason="STOP",
        )

    async def generate_structured(self, **_kwargs: Any) -> StructuredLLMResult[StructuredSampleOutput]:
        if self._error is not None:
            raise self._error
        sample = StructuredSampleOutput(
            summary="Gemini structured output works.",
            keywords=["gemini", "pydantic"],
            confidence="high",
        )
        return StructuredLLMResult[StructuredSampleOutput](
            data=sample,
            raw_text=sample.model_dump_json(),
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage=LLMUsage(prompt_tokens=15, completion_tokens=10, total_tokens=25),
            latency_ms=19.0,
            finish_reason="STOP",
        )


def test_llm_test_endpoint_restricted_to_development_mode() -> None:
    """POST /api/v1/llm/test must not be exposed in production, staging, or test envs."""
    for env_name in ("production", "staging", "test"):
        app = create_app(
            settings=Settings(
                app_env=env_name,
                allow_synthetic_providers_in_production=(env_name == "production"),
                gemini_api_key=None,
            )
        )
        with TestClient(app) as client:
            resp = client.post("/api/v1/llm/test", json={"prompt": "Hello"})
            assert resp.status_code == 404


def test_llm_test_endpoint_returns_503_when_unconfigured_in_dev() -> None:
    """In development mode without GEMINI_API_KEY, /health works and /llm/test returns 503."""
    app = create_app(settings=Settings(app_env="development", gemini_api_key=None))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        resp = client.post("/api/v1/llm/test", json={"prompt": "Hello"})
        assert resp.status_code == 503


def test_llm_lifecycle_initializes_reuses_and_closes_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FastAPI lifespan should initialize one provider, reuse it across requests, and close it."""
    aclose_mock = AsyncMock()
    generate_mock = AsyncMock(
        return_value=LLMResponse(
            content="From lifespan singleton",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            latency_ms=5.0,
        )
    )
    fake_provider = type(
        "SpyProvider",
        (),
        {
            "provider_name": "gemini",
            "generate": generate_mock,
            "aclose": aclose_mock,
        },
    )()

    factory_calls = 0

    def fake_factory(_settings: Settings) -> Any:
        nonlocal factory_calls
        factory_calls += 1
        return fake_provider

    monkeypatch.setattr("app.main.create_llm_provider", fake_factory)

    app = create_app(
        settings=Settings(
            app_env="development",
            gemini_api_key=SecretStr("fake-dev-key"),
        )
    )
    with TestClient(app) as client:
        r1 = client.post("/api/v1/llm/test", json={"prompt": "First call"})
        r2 = client.post("/api/v1/llm/test", json={"prompt": "Second call"})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1.json()["content"] == "From lifespan singleton"
        assert factory_calls == 1
        assert generate_mock.await_count == 2

    aclose_mock.assert_awaited_once()


def test_llm_test_endpoint_plain_and_structured_modes() -> None:
    """Development endpoint supports plain text and Pydantic-validated structured output."""
    app = create_app(settings=Settings(app_env="development", gemini_api_key=None))
    app.dependency_overrides[get_llm_service] = lambda: FakeLLMService()

    with TestClient(app) as client:
        plain_resp = client.post(
            "/api/v1/llm/test",
            json={"prompt": "Say hello", "system_instruction": "Be helpful."},
        )
        assert plain_resp.status_code == 200
        plain_data = plain_resp.json()
        assert plain_data["structured"] is False
        assert plain_data["content"] == "Mocked Gemini answer."
        assert plain_data["provider"] == "gemini"

        struct_resp = client.post(
            "/api/v1/llm/test",
            json={"prompt": "Summarize MCP", "structured": True},
        )
        assert struct_resp.status_code == 200
        struct_data = struct_resp.json()
        assert struct_data["structured"] is True
        assert struct_data["structured_data"]["confidence"] == "high"
        assert struct_data["structured_data"]["keywords"] == ["gemini", "pydantic"]


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (LLMRateLimitError("quota", provider="gemini"), 429),
        (LLMTimeoutError("timeout", provider="gemini"), 504),
        (LLMAuthenticationError("bad key", provider="gemini"), 502),
        (LLMMalformedResponseError("invalid json", provider="gemini"), 502),
    ],
)
def test_llm_test_endpoint_maps_errors_to_safe_http_codes(
    error: Exception,
    expected_status: int,
) -> None:
    """LLM domain exceptions map cleanly to safe HTTP status codes."""
    app = create_app(settings=Settings(app_env="development", gemini_api_key=None))
    app.dependency_overrides[get_llm_service] = lambda: FakeLLMService(error=error)

    with TestClient(app) as client:
        resp = client.post("/api/v1/llm/test", json={"prompt": "Trigger error"})
        assert resp.status_code == expected_status
