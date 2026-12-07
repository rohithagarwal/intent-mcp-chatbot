"""Live Gemini end-to-end integration test for Phase 4 Skill-Based Agent.

Run explicitly when GEMINI_API_KEY is configured in backend/.env:
    pytest -m integration -v
"""

import asyncio

import pytest

from app.agent.orchestrator import SkillBasedAgent
from app.config import Settings
from app.llm.factory import create_llm_provider
from app.main import build_default_skill_registry
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.schemas import ExecutionContext


@pytest.mark.integration
def test_agent_end_to_end_live_with_gemini() -> None:
    """Verify real Gemini intent + synthetic skill execution + grounded synthesis."""
    settings = Settings()
    if settings.gemini_api_key is None:
        pytest.skip("GEMINI_API_KEY is not configured in backend/.env.")

    async def _run() -> None:
        provider = create_llm_provider(settings)
        llm_service = LLMService(provider=provider, settings=settings)
        intent_service = IntentService(llm_service=llm_service, settings=settings)
        registry = build_default_skill_registry()
        agent = SkillBasedAgent(
            intent_service=intent_service,
            llm_service=llm_service,
            registry=registry,
            settings=settings,
        )
        ctx = ExecutionContext(
            request_id="req-live-agent-check",
            granted_permissions=frozenset(
                {"db:read", "api:read", "documents:read", "business:execute"}
            ),
        )
        try:
            single_res = await agent.handle_query("Show me Rohit's pending projects.", ctx)
            assert single_res.status == "completed"
            assert single_res.selected_skills == ["database"]
            assert single_res.execution_trace.overall_status == "success"
            assert len(single_res.sources) > 0
            assert len(single_res.answer) > 0

            multi_res = await agent.handle_query(
                "Compare Rohit's projects with the project allocation policy.",
                ctx,
            )
            assert multi_res.status == "completed"
            assert multi_res.selected_skills == ["database", "document", "business"]
            assert multi_res.execution_trace.overall_status == "success"
            assert len(multi_res.sources) >= 2
            assert len(multi_res.answer) > 0
        finally:
            await llm_service.aclose()

    asyncio.run(_run())
