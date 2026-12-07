"""Unit tests for Phase 2 LLM configuration, Gemini adapter, factory, and LLMService."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from google.genai import errors as genai_errors
from pydantic import BaseModel, Field, SecretStr

from app.config import Settings
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMMalformedResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.llm.factory import (
    _PROVIDER_REGISTRY,
    create_llm_provider,
    get_registered_providers,
    register_llm_provider,
)
from app.llm.providers.gemini import GeminiProvider
from app.llm.schemas import LLMMessage, LLMRequest, LLMResponse, LLMUsage
from app.services.llm_service import LLMService


class SampleIntentLikeSchema(BaseModel):
    """Test-only structured output schema for validating Pydantic parsing."""

    topic: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "app_env": "test",
        "llm_provider": "gemini",
        "llm_model": "gemini-3.5-flash-lite",
        "gemini_api_key": SecretStr("unit-test-placeholder-value"),
        "llm_timeout_seconds": 15.0,
        "llm_max_retries": 2,
        "llm_retry_base_delay_seconds": 0.5,
        "llm_retry_max_delay_seconds": 4.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_gemini_response(
    text: str | None = "Hello from Gemini",
    prompt_tokens: int = 10,
    candidates_tokens: int = 5,
    total_tokens: int = 15,
    finish_reason: str = "STOP",
) -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        usage_metadata=SimpleNamespace(
            prompt_token_count=prompt_tokens,
            candidates_token_count=candidates_tokens,
            total_token_count=total_tokens,
        ),
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(value=finish_reason))],
    )


def test_settings_protects_gemini_api_key_with_secret_str() -> None:
    """API key must be wrapped in SecretStr and blank values treated as None."""
    secret_marker = "do-not-leak-this-secret-value"
    settings = _make_settings(gemini_api_key=SecretStr(secret_marker))
    assert isinstance(settings.gemini_api_key, SecretStr)
    assert secret_marker not in repr(settings)
    assert secret_marker not in str(settings)

    blank_settings = Settings(app_env="test", gemini_api_key="")
    assert blank_settings.gemini_api_key is None


def test_factory_rejects_missing_api_key_and_unknown_provider() -> None:
    """Factory should raise LLMConfigurationError for missing keys or unknown providers."""
    with pytest.raises(LLMConfigurationError):
        create_llm_provider(_make_settings(gemini_api_key=None))

    with pytest.raises(LLMConfigurationError):
        create_llm_provider(_make_settings(llm_provider="nonexistent-provider"))

    assert "gemini" in get_registered_providers()


def test_factory_supports_registering_future_providers() -> None:
    """Provider registry allows registering new adapters without rewriting factory logic."""

    class DummyProvider(BaseLLMProvider):
        @property
        def provider_name(self) -> str:
            return "dummy"

        async def generate(self, request: LLMRequest) -> LLMResponse:
            return LLMResponse(content="ok", provider="dummy", model="dummy-1")

    register_llm_provider("dummy", lambda _settings: DummyProvider())
    try:
        provider = create_llm_provider(_make_settings(llm_provider="dummy"))
        assert provider.provider_name == "dummy"
    finally:
        _PROVIDER_REGISTRY.pop("dummy", None)


def test_gemini_provider_initializes_developer_api_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """GeminiProvider must target Developer API (vertexai=False) with millisecond timeout."""
    captured: dict[str, Any] = {}

    class FakeGenAIClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)
            self.aio = SimpleNamespace(aclose=AsyncMock())

    monkeypatch.setattr("app.llm.providers.gemini.genai.Client", FakeGenAIClient)

    settings = _make_settings(
        gemini_api_key=SecretStr("fake-key-for-init-test"),
        llm_timeout_seconds=12.5,
    )
    provider = GeminiProvider(settings=settings)

    assert provider.provider_name == "gemini"
    assert captured["vertexai"] is False
    assert captured["api_key"] == "fake-key-for-init-test"
    assert captured["http_options"].timeout == 12500


def test_gemini_provider_generate_text_and_structured_and_aclose() -> None:
    """GeminiProvider maps system/user/assistant turns, structured config, usage, and aclose."""
    recorded_calls: list[dict[str, Any]] = []

    async def fake_generate_content(**kwargs: Any) -> SimpleNamespace:
        recorded_calls.append(kwargs)
        if kwargs["config"].response_mime_type == "application/json":
            return _make_gemini_response(text='{"topic": "mcp", "confidence": 0.95}')
        return _make_gemini_response(text="Structured explanation.")

    aclose_mock = AsyncMock()
    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=fake_generate_content),
            aclose=aclose_mock,
        )
    )
    provider = GeminiProvider(settings=_make_settings(), client=fake_client)

    text_req = LLMRequest(
        messages=[
            LLMMessage(role="system", content="Be concise."),
            LLMMessage(role="user", content="Hi"),
            LLMMessage(role="assistant", content="Hello!"),
            LLMMessage(role="user", content="Explain MCP."),
        ]
    )
    text_resp = asyncio.run(provider.generate(text_req))

    assert text_resp.content == "Structured explanation."
    assert text_resp.provider == "gemini"
    assert text_resp.model == "gemini-3.5-flash-lite"
    assert text_resp.usage == LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    assert text_resp.finish_reason == "STOP"

    first_call = recorded_calls[0]
    assert first_call["config"].system_instruction == "Be concise."
    assert [c.role for c in first_call["contents"]] == ["user", "model", "user"]

    structured_req = LLMRequest(
        messages=[LLMMessage(role="user", content="Topic and confidence?")],
        response_schema=SampleIntentLikeSchema,
    )
    asyncio.run(provider.generate(structured_req))
    second_call = recorded_calls[1]
    assert second_call["config"].response_mime_type == "application/json"
    assert (
        second_call["config"].response_json_schema
        == SampleIntentLikeSchema.model_json_schema()
    )

    asyncio.run(provider.aclose())
    aclose_mock.assert_awaited_once()


@pytest.mark.parametrize(
    ("exc_factory", "expected_error", "expected_retryable"),
    [
        (
            lambda: genai_errors.ClientError(401, {"error": {"message": "bad key"}}),
            LLMAuthenticationError,
            False,
        ),
        (
            lambda: genai_errors.ClientError(403, {"error": {"message": "forbidden"}}),
            LLMAuthenticationError,
            False,
        ),
        (
            lambda: genai_errors.ClientError(429, {"error": {"message": "quota exceeded"}}),
            LLMRateLimitError,
            True,
        ),
        (
            lambda: genai_errors.ClientError(400, {"error": {"message": "bad argument"}}),
            LLMProviderError,
            False,
        ),
        (
            lambda: genai_errors.ServerError(503, {"error": {"message": "unavailable"}}),
            LLMProviderError,
            True,
        ),
        (
            lambda: genai_errors.ServerError(504, {"error": {"message": "deadline"}}),
            LLMTimeoutError,
            True,
        ),
        (
            lambda: httpx.ReadTimeout("timed out"),
            LLMTimeoutError,
            True,
        ),
        (
            lambda: httpx.ConnectError("connection dropped"),
            LLMProviderError,
            True,
        ),
    ],
)
def test_gemini_provider_maps_sdk_and_transport_errors(
    exc_factory: Any,
    expected_error: type[Exception],
    expected_retryable: bool,
) -> None:
    """SDK and network exceptions translate cleanly to domain errors with retryability flags."""

    async def failing_generate(**_kwargs: Any) -> Any:
        raise exc_factory()

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=failing_generate),
            aclose=AsyncMock(),
        )
    )
    provider = GeminiProvider(settings=_make_settings(), client=fake_client)
    req = LLMRequest(messages=[LLMMessage(role="user", content="Ping")])

    with pytest.raises(expected_error) as exc_info:
        asyncio.run(provider.generate(req))
    assert exc_info.value.retryable is expected_retryable


def test_gemini_provider_rejects_empty_response_text() -> None:
    """Empty response text from Gemini should raise LLMMalformedResponseError."""

    async def empty_generate(**_kwargs: Any) -> SimpleNamespace:
        return _make_gemini_response(text="   ", finish_reason="SAFETY")

    fake_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(generate_content=empty_generate),
            aclose=AsyncMock(),
        )
    )
    provider = GeminiProvider(settings=_make_settings(), client=fake_client)
    req = LLMRequest(messages=[LLMMessage(role="user", content="Ping")])

    with pytest.raises(LLMMalformedResponseError):
        asyncio.run(provider.generate(req))


def test_llm_service_retries_transient_errors_with_backoff_and_jitter() -> None:
    """Transient errors retry with bounded exponential backoff + jitter until success."""

    class FlakyProvider(BaseLLMProvider):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "gemini"

        async def generate(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            if self.calls == 1:
                raise LLMTimeoutError("timeout", provider="gemini")
            if self.calls == 2:
                raise LLMRateLimitError("rate limit", provider="gemini")
            return LLMResponse(
                content="Recovered after retries",
                provider="gemini",
                model="gemini-3.5-flash-lite",
                latency_ms=12.0,
            )

    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)

    # Deterministic midpoint jitter so exponential caps (0.5s, 1.0s) are verifiable
    def midpoint_jitter(low: float, high: float) -> float:
        return (low + high) / 2.0

    service = LLMService(
        provider=FlakyProvider(),
        settings=_make_settings(
            llm_max_retries=2,
            llm_retry_base_delay_seconds=0.5,
            llm_retry_max_delay_seconds=4.0,
        ),
        sleep_fn=fake_sleep,
        jitter_fn=midpoint_jitter,
    )

    result = asyncio.run(
        service.generate_text([LLMMessage(role="user", content="Hello")])
    )
    assert result.content == "Recovered after retries"
    assert recorded_sleeps == [0.25, 0.5]


def test_llm_service_does_not_retry_non_retryable_errors() -> None:
    """Auth and schema errors must fail immediately without retries."""

    class AuthFailingProvider(BaseLLMProvider):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "gemini"

        async def generate(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            raise LLMAuthenticationError("invalid key", provider="gemini")

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    provider = AuthFailingProvider()
    service = LLMService(provider=provider, settings=_make_settings(), sleep_fn=fake_sleep)

    with pytest.raises(LLMAuthenticationError):
        asyncio.run(service.generate_text([LLMMessage(role="user", content="Hello")]))

    assert provider.calls == 1
    assert sleeps == []


def test_llm_service_structured_validation_and_malformed_rejection() -> None:
    """LLMService validates structured JSON locally and rejects schema violations."""

    class StructuredMockProvider(BaseLLMProvider):
        def __init__(self, payload: str) -> None:
            self._payload = payload
            self.calls = 0

        @property
        def provider_name(self) -> str:
            return "gemini"

        async def generate(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            return LLMResponse(
                content=self._payload,
                provider="gemini",
                model="gemini-3.5-flash-lite",
                latency_ms=8.0,
            )

    valid_service = LLMService(
        provider=StructuredMockProvider('```json\n{"topic": "security", "confidence": 0.9}\n```'),
        settings=_make_settings(),
    )
    structured = asyncio.run(
        valid_service.generate_structured(
            [LLMMessage(role="user", content="Analyze")],
            SampleIntentLikeSchema,
        )
    )
    assert structured.data.topic == "security"
    assert structured.data.confidence == 0.9

    bad_provider = StructuredMockProvider('{"topic": "security", "confidence": 5.0}')
    invalid_service = LLMService(provider=bad_provider, settings=_make_settings())
    with pytest.raises(LLMMalformedResponseError):
        asyncio.run(
            invalid_service.generate_structured(
                [LLMMessage(role="user", content="Analyze")],
                SampleIntentLikeSchema,
            )
        )
    assert bad_provider.calls == 1


def test_llm_service_never_logs_gemini_api_key_on_failure(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authentication failures must never leak GEMINI_API_KEY in exceptions or logs."""
    secret_value = "AIza-fake-unit-test-secret-marker-9876"

    async def unauthorized_generate(**_kwargs: Any) -> Any:
        raise genai_errors.ClientError(
            401, {"error": {"message": f"Invalid key {secret_value}"}}
        )

    class FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            self.aio = SimpleNamespace(
                models=SimpleNamespace(generate_content=unauthorized_generate),
                aclose=AsyncMock(),
            )

    monkeypatch.setattr("app.llm.providers.gemini.genai.Client", FakeClient)

    settings = _make_settings(gemini_api_key=SecretStr(secret_value))
    provider = GeminiProvider(settings=settings)
    service = LLMService(provider=provider, settings=settings)

    with caplog.at_level("INFO"):
        with pytest.raises(LLMAuthenticationError) as exc_info:
            asyncio.run(service.generate_text([LLMMessage(role="user", content="Hi")]))

    assert secret_value not in str(exc_info.value)
    assert secret_value not in caplog.text
