"""Live Gemini integration tests for Phase 3 intent detection.

Run explicitly when GEMINI_API_KEY is configured in backend/.env:
    pytest -m integration -v
"""

import asyncio

import pytest

from app.config import Settings
from app.intent.schemas import IntentName
from app.llm.factory import create_llm_provider
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService


def _get_live_settings_or_skip() -> Settings:
    settings = Settings()
    if settings.gemini_api_key is None:
        pytest.skip("GEMINI_API_KEY is not configured in backend/.env.")
    return settings


@pytest.mark.integration
def test_intent_detection_live_with_gemini() -> None:
    """Verify real Gemini intent classification across clear, broad, missing, and unsupported queries."""
    settings = _get_live_settings_or_skip()

    async def _run() -> None:
        provider = create_llm_provider(settings)
        llm_service = LLMService(provider=provider, settings=settings)
        intent_service = IntentService(llm_service=llm_service, settings=settings)
        try:
            pending_res = (
                await intent_service.detect_intent("Show me the pending projects assigned to John.")
            ).result
            assert pending_res.intent == IntentName.GET_PROJECTS
            assert pending_res.entities.employee_name == "John"
            assert pending_res.entities.project_status == "pending"
            assert pending_res.requires_clarification is False

            broad_res = (await intent_service.detect_intent("Show all projects")).result
            assert broad_res.intent == IntentName.GET_PROJECTS
            assert broad_res.requires_clarification is False

            dept_ref_res = (
                await intent_service.detect_intent("Tell me about that department.")
            ).result
            assert dept_ref_res.intent == IntentName.GET_DEPARTMENT_INFO
            assert dept_ref_res.requires_clarification is True
            assert len(dept_ref_res.required_parameters_missing) >= 1

            compare_missing_res = (
                await intent_service.detect_intent(
                    "Compare the employee's assigned projects with the project allocation policy."
                )
            ).result
            assert compare_missing_res.intent == IntentName.COMPARE_PROJECTS_WITH_POLICY
            assert compare_missing_res.requires_clarification is True
            assert any(
                g.parameter_group == "employee_identifier"
                for g in compare_missing_res.required_parameters_missing
            )

            greeting_res = (await intent_service.detect_intent("Hello, what can you do?")).result
            assert greeting_res.intent == IntentName.GENERAL_CONVERSATION
            assert greeting_res.is_supported is True
            assert greeting_res.requires_clarification is False

            unsupported_res = (
                await intent_service.detect_intent("Write a short poem about ocean waves.")
            ).result
            assert unsupported_res.intent == IntentName.UNSUPPORTED
            assert unsupported_res.is_supported is False
            assert unsupported_res.requires_clarification is False
        finally:
            await llm_service.aclose()

    asyncio.run(_run())
