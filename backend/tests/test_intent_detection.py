"""Comprehensive unit tests for Phase 3 intent detection, schemas, and validator."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.intent.catalog import INTENT_CATALOG, PARAMETER_GROUPS
from app.intent.detector import IntentDetector
from app.intent.schemas import (
    IntentEntities,
    IntentInputError,
    IntentName,
    LLMIntentOutput,
)
from app.intent.validator import validate_and_normalize_query, validate_intent_output
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import LLMMalformedResponseError
from app.llm.schemas import LLMRequest, LLMResponse, LLMUsage
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService


class StubStructuredProvider(BaseLLMProvider):
    """In-memory provider stub returning canned JSON payloads for intent tests."""

    def __init__(self, json_payload: str) -> None:
        self._payload = json_payload
        self.requests: list[LLMRequest] = []

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return LLMResponse(
            content=self._payload,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage=LLMUsage(prompt_tokens=80, completion_tokens=40, total_tokens=120),
            latency_ms=25.0,
            finish_reason="STOP",
        )


def _make_settings() -> Settings:
    return Settings(
        app_env="test",
        gemini_api_key=SecretStr("unit-test-key"),
        intent_min_confidence=0.55,
        intent_llm_temperature=0.0,
        intent_max_query_length=4000,
    )


def test_intent_catalog_is_single_source_of_truth() -> None:
    """INTENT_CATALOG and IntentName must stay 1-to-1 aligned."""
    assert set(INTENT_CATALOG.keys()) == set(IntentName)


def test_input_validation_rejects_blank_and_oversized_queries() -> None:
    """Pre-LLM validation rejects blank queries and >4000-character payloads."""
    with pytest.raises(IntentInputError):
        validate_and_normalize_query("   \n\t  ", max_length=4000)

    with pytest.raises(IntentInputError):
        validate_and_normalize_query("a" * 4001, max_length=4000)

    normalized = validate_and_normalize_query("  Show   pending \n projects  for   John  ")
    assert normalized == "Show pending projects for John"


def test_detector_uses_existing_llm_service_without_creating_new_client() -> None:
    """IntentDetector must call LLMService.generate_structured with LLMIntentOutput."""
    llm_json = LLMIntentOutput(
        intent=IntentName.GET_PROJECTS,
        entities=IntentEntities(employee_name="John", project_status="pending"),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.96,
        classification_summary="User wants pending projects assigned to John.",
    ).model_dump_json()

    provider = StubStructuredProvider(llm_json)
    llm_service = LLMService(provider=provider, settings=_make_settings())
    detector = IntentDetector(llm_service=llm_service, settings=_make_settings())

    execution = asyncio.run(detector.detect("  Show me   John's pending projects. "))

    assert len(provider.requests) == 1
    assert provider.requests[0].response_schema is LLMIntentOutput
    assert provider.requests[0].temperature == 0.0
    assert execution.result.normalized_query == "Show me John's pending projects."
    assert execution.result.intent == IntentName.GET_PROJECTS
    assert execution.result.entities.employee_name == "John"
    assert execution.result.entities.project_status == "pending"
    assert execution.result.required_parameters_missing == []
    assert execution.result.requires_clarification is False
    assert execution.result.is_low_confidence is False


def test_broad_queries_succeed_without_mandatory_filters() -> None:
    """Broad listing queries for projects, tasks, documents, and departments are valid."""
    for intent_name, query in (
        (IntentName.GET_PROJECTS, "Show all projects"),
        (IntentName.GET_TASKS, "Show all tasks"),
        (IntentName.SEARCH_DOCUMENTS, "Search company documents"),
        (IntentName.GET_DEPARTMENT_INFO, "Show all departments"),
    ):
        output = LLMIntentOutput(
            intent=intent_name,
            entities=IntentEntities(),
            requires_clarification=False,
            is_supported=True,
            confidence=0.91,
            classification_summary=f"Broad query for {intent_name.value}.",
        )
        result = validate_intent_output(query, output, min_confidence=0.55)
        assert result.intent == intent_name
        assert result.required_parameters_missing == []
        assert result.requires_clarification is False
        assert result.clarification_question is None
        assert result.is_supported is True


def test_get_department_info_catches_unresolved_reference() -> None:
    """Unresolved references like 'that department' must require department clarification."""
    output = LLMIntentOutput(
        intent=IntentName.GET_DEPARTMENT_INFO,
        entities=IntentEntities(department_name=None),
        required_parameters_missing=[],
        requires_clarification=False,
        clarification_question=None,
        is_supported=True,
        confidence=0.82,
    )
    result = validate_intent_output(
        "Tell me about that department",
        output,
        min_confidence=0.55,
    )
    assert result.requires_clarification is True
    assert result.required_parameters_missing == [PARAMETER_GROUPS["department_identifier"]]
    assert result.clarification_question is not None


def test_low_confidence_alone_does_not_force_clarification() -> None:
    """Low confidence flags uncertainty independently without triggering clarification."""
    output = LLMIntentOutput(
        intent=IntentName.GET_EMPLOYEE_DETAILS,
        entities=IntentEntities(employee_name="Rohith"),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.40,
        classification_summary="Looking up employee Rohith.",
    )
    result = validate_intent_output(
        "Find details for Rohith",
        output,
        min_confidence=0.55,
    )
    assert result.is_low_confidence is True
    assert result.requires_clarification is False
    assert result.clarification_question is None


def test_validator_resolves_contradictory_llm_outputs() -> None:
    """Validator corrects contradictory flags across unsupported, ambiguous, and missing params."""
    # 1. unsupported with is_supported=True and requires_clarification=True
    unsupported_out = LLMIntentOutput(
        intent=IntentName.UNSUPPORTED,
        is_supported=True,
        requires_clarification=True,
        clarification_question="Why?",
        required_parameters_missing=["employee_name"],
        confidence=0.9,
    )
    res_unsupported = validate_intent_output("Write a poem", unsupported_out, min_confidence=0.55)
    assert res_unsupported.is_supported is False
    assert res_unsupported.requires_clarification is False
    assert res_unsupported.clarification_question is None
    assert res_unsupported.required_parameters_missing == []

    # 2. ambiguous without requires_clarification or question
    ambiguous_out = LLMIntentOutput(
        intent=IntentName.AMBIGUOUS,
        requires_clarification=False,
        clarification_question=None,
        confidence=0.65,
    )
    res_ambiguous = validate_intent_output("Check John's stuff", ambiguous_out, min_confidence=0.55)
    assert res_ambiguous.is_supported is True
    assert res_ambiguous.requires_clarification is True
    assert res_ambiguous.clarification_question is not None

    # 3. missing required fields on compare_projects_with_policy without clarification
    compare_out = LLMIntentOutput(
        intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
        entities=IntentEntities(policy_topic="project allocation policy"),
        required_parameters_missing=[],
        requires_clarification=False,
        clarification_question=None,
        confidence=0.88,
    )
    res_compare = validate_intent_output(
        "Compare the employee's assigned projects with the project allocation policy.",
        compare_out,
        min_confidence=0.55,
    )
    assert res_compare.requires_clarification is True
    assert res_compare.required_parameters_missing == [PARAMETER_GROUPS["employee_identifier"]]
    assert res_compare.clarification_question is not None

    # 4. LLM claims employee_name missing even though employee_name is populated,
    #    and provides a spurious clarification question when nothing is missing.
    spurious_out = LLMIntentOutput(
        intent=IntentName.GET_EMPLOYEE_DETAILS,
        entities=IntentEntities(employee_name="Rohith"),
        required_parameters_missing=["employee_name"],
        requires_clarification=False,
        clarification_question="Which employee?",
        confidence=0.95,
    )
    res_spurious = validate_intent_output(
        "Find employee details of Rohith",
        spurious_out,
        min_confidence=0.55,
    )
    assert res_spurious.required_parameters_missing == []
    assert res_spurious.requires_clarification is False
    assert res_spurious.clarification_question is None


def test_general_conversation_clears_spurious_clarification() -> None:
    """general_conversation is always supported and does not require clarification."""
    output = LLMIntentOutput(
        intent=IntentName.GENERAL_CONVERSATION,
        requires_clarification=True,
        clarification_question="Anything else?",
        required_parameters_missing=["employee_name"],
        confidence=0.97,
    )
    result = validate_intent_output("Hello! What can you do?", output, min_confidence=0.55)
    assert result.is_supported is True
    assert result.requires_clarification is False
    assert result.clarification_question is None
    assert result.required_parameters_missing == []


def test_invalid_model_json_raises_malformed_response_error() -> None:
    """Invalid JSON or invalid intent enum from LLM raises LLMMalformedResponseError."""
    bad_provider = StubStructuredProvider('{"intent": "hack_database", "confidence": 0.9}')
    llm_service = LLMService(provider=bad_provider, settings=_make_settings())
    detector = IntentDetector(llm_service=llm_service, settings=_make_settings())

    with pytest.raises(LLMMalformedResponseError):
        asyncio.run(detector.detect("Show all projects"))


def test_intent_service_sanitizes_outputs_and_never_logs_full_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """IntentService never logs complete user queries and sanitizes model text outputs."""
    secret_query_phrase = "CONFIDENTIAL_QUERY_MARKER_JOHN_SALARY_12345"
    llm_json = LLMIntentOutput(
        intent=IntentName.GET_EMPLOYEE_DETAILS,
        entities=IntentEntities(employee_name="John\x00  Doe"),
        requires_clarification=False,
        is_supported=True,
        confidence=0.92,
        classification_summary="Look up\x07 employee   details.",
    ).model_dump_json()

    provider = StubStructuredProvider(llm_json)
    llm_service = LLMService(provider=provider, settings=_make_settings())
    service = IntentService(llm_service=llm_service, settings=_make_settings())

    with caplog.at_level("INFO"):
        execution = asyncio.run(service.detect_intent(f"Find details for {secret_query_phrase}"))

    assert execution.result.entities.employee_name == "John Doe"
    assert execution.result.classification_summary == "Look up employee details."
    assert secret_query_phrase not in caplog.text
    assert "Intent detection completed" in caplog.text
