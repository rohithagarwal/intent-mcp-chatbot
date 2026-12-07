"""Live integration tests for the Google Gemini Developer API.

Run explicitly when GEMINI_API_KEY is configured in backend/.env:
    pytest -m integration -v
"""

import asyncio

import pytest

from app.config import Settings
from app.llm.factory import create_llm_provider
from app.llm.schemas import LLMMessage
from app.models.llm import StructuredSampleOutput
from app.services.llm_service import LLMService


def _get_live_settings_or_skip() -> Settings:
    settings = Settings()
    if settings.gemini_api_key is None:
        pytest.skip("GEMINI_API_KEY is not configured in backend/.env.")
    return settings


@pytest.mark.integration
def test_gemini_live_text_and_structured_generation() -> None:
    """Verify real end-to-end text and structured JSON calls against Gemini Developer API."""
    settings = _get_live_settings_or_skip()

    async def _run() -> None:
        provider = create_llm_provider(settings)
        service = LLMService(provider=provider, settings=settings)
        try:
            text_result = await service.generate_text(
                messages=[
                    LLMMessage(role="system", content="Reply in one concise sentence."),
                    LLMMessage(role="user", content="Confirm connectivity in plain text."),
                ]
            )
            assert text_result.provider == "gemini"
            assert len(text_result.content) > 0

            structured_result = await service.generate_structured(
                messages=[
                    LLMMessage(
                        role="user",
                        content="Summarize what Model Context Protocol (MCP) does in one sentence.",
                    )
                ],
                response_schema=StructuredSampleOutput,
            )
            assert structured_result.provider == "gemini"
            assert len(structured_result.data.summary) > 0
            assert structured_result.data.confidence in ("high", "medium", "low")
        finally:
            await service.aclose()

    asyncio.run(_run())
