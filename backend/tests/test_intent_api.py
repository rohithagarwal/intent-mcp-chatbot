"""FastAPI endpoint tests for Phase 3 POST /api/v1/intent/detect."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.intent import get_intent_service
from app.config import Settings
from app.intent.catalog import PARAMETER_GROUPS
from app.intent.detector import IntentDetectionExecution
from app.intent.schemas import IntentDetectionResult, IntentEntities, IntentName
from app.llm.exceptions import (
    LLMMalformedResponseError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.llm.schemas import LLMUsage
from app.main import create_app


class StubIntentService:
    """Stub IntentService for testing API behavior without live Gemini calls."""

    def __init__(
        self,
        *,
        result: IntentDetectionResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self._result = result
        self._error = error

    async def detect_intent(self, query: str) -> IntentDetectionExecution:
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return IntentDetectionExecution(
            result=self._result.model_copy(update={"normalized_query": query}),
            provider="gemini",
            model="gemini-3.5-flash-lite",
            latency_ms=18.4,
            usage=LLMUsage(prompt_tokens=90, completion_tokens=35, total_tokens=125),
        )


def test_intent_detect_endpoint_returns_structured_result() -> None:
    """POST /api/v1/intent/detect returns validated intent, entities, and telemetry."""
    stub_result = IntentDetectionResult(
        normalized_query="Show me John's pending projects.",
        intent=IntentName.GET_PROJECTS,
        entities=IntentEntities(employee_name="John", project_status="pending"),
        required_parameters_missing=[],
        requires_clarification=False,
        clarification_question=None,
        is_supported=True,
        confidence=0.94,
        is_low_confidence=False,
        classification_summary="Retrieve pending projects assigned to John.",
    )
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    app.dependency_overrides[get_intent_service] = lambda: StubIntentService(result=stub_result)

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/intent/detect",
            json={"query": "  Show me   John's pending projects.  "},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["normalized_query"] == "Show me John's pending projects."
    assert body["intent"] == "get_projects"
    assert body["entities"]["employee_name"] == "John"
    assert body["entities"]["project_status"] == "pending"
    assert body["required_parameters_missing"] == []
    assert body["requires_clarification"] is False
    assert body["is_supported"] is True
    assert body["is_low_confidence"] is False
    assert body["provider"] == "gemini"
    assert body["classification_summary"] == "Retrieve pending projects assigned to John."


def test_intent_detect_endpoint_returns_missing_parameter_group() -> None:
    """Missing required parameters return consistent MissingParameterGroup objects."""
    stub_result = IntentDetectionResult(
        normalized_query="Compare assigned projects with the project allocation policy.",
        intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
        entities=IntentEntities(policy_topic="project allocation policy"),
        required_parameters_missing=[PARAMETER_GROUPS["employee_identifier"]],
        requires_clarification=True,
        clarification_question="Which employee's assigned projects should I compare?",
        is_supported=True,
        confidence=0.89,
        is_low_confidence=False,
        classification_summary="Compare an employee's projects with the project allocation policy.",
    )
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    app.dependency_overrides[get_intent_service] = lambda: StubIntentService(result=stub_result)

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/intent/detect",
            json={"query": "Compare assigned projects with the project allocation policy."},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["requires_clarification"] is True
    assert body["required_parameters_missing"] == [
        {
            "parameter_group": "employee_identifier",
            "accepted_fields": ["employee_name", "employee_id"],
        }
    ]


def test_intent_detect_rejects_invalid_inputs_with_422() -> None:
    """Blank queries, >4000-char payloads, and extra fields are rejected before LLM calls."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    app.dependency_overrides[get_intent_service] = lambda: StubIntentService(
        error=AssertionError("Should not reach service on invalid input")
    )

    with TestClient(app) as client:
        assert client.post("/api/v1/intent/detect", json={"query": "   \n  "}).status_code == 422
        assert client.post("/api/v1/intent/detect", json={"query": "x" * 4001}).status_code == 422
        assert (
            client.post(
                "/api/v1/intent/detect",
                json={"query": "Hello", "unexpected": True},
            ).status_code
            == 422
        )


def test_intent_detect_returns_503_when_llm_unconfigured() -> None:
    """When GEMINI_API_KEY is unset, POST /api/v1/intent/detect returns 503 cleanly."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    with TestClient(app) as client:
        resp = client.post("/api/v1/intent/detect", json={"query": "Show all projects"})
        assert resp.status_code == 503


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (LLMRateLimitError("quota", provider="gemini"), 429),
        (LLMTimeoutError("timeout", provider="gemini"), 504),
        (LLMMalformedResponseError("bad json", provider="gemini"), 502),
    ],
)
def test_intent_detect_maps_llm_errors_to_http(
    error: Exception,
    expected_status: int,
) -> None:
    """Upstream LLM failures map cleanly to safe HTTP error codes."""
    app = create_app(settings=Settings(app_env="test", gemini_api_key=None))
    app.dependency_overrides[get_intent_service] = lambda: StubIntentService(error=error)

    with TestClient(app) as client:
        resp = client.post("/api/v1/intent/detect", json={"query": "Show all projects"})
        assert resp.status_code == expected_status
