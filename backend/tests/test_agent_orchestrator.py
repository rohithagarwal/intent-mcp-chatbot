"""Unit tests for Phase 4 SkillSelector, PlanValidator, SkillExecutor, and SkillBasedAgent."""

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

from app.agent.executor import SkillExecutor
from app.agent.orchestrator import SkillBasedAgent
from app.agent.plan_validator import validate_and_order_execution_plan
from app.agent.schemas import ExecutionPlan, PlannedSkillStep, PlanValidationError
from app.agent.selector import SkillSelector
from app.config import Settings
from app.intent.catalog import PARAMETER_GROUPS
from app.intent.schemas import IntentDetectionResult, IntentEntities, IntentName, LLMIntentOutput
from app.llm.base import BaseLLMProvider
from app.llm.exceptions import LLMTimeoutError
from app.llm.schemas import LLMRequest, LLMResponse, LLMUsage
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.api_skill import APISkill
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.business_skill import BusinessSkill
from app.skills.database_skill import DatabaseSkill
from app.skills.document_skill import DocumentSkill
from app.skills.providers.synthetic import (
    SyntheticAPIDataProvider,
    SyntheticDatabaseDataProvider,
    SyntheticDocumentDataProvider,
)
from app.skills.registry import SkillRegistry
from app.skills.schemas import ExecutionContext, SkillResult


class ScriptedLLMProvider(BaseLLMProvider):
    """Deterministic stub provider supporting structured intent + text synthesis calls."""

    def __init__(
        self,
        *,
        intent_output: LLMIntentOutput | None = None,
        synthesis_text: str = "Synthesized grounded response from synthetic data.",
        fail_synthesis: bool = False,
    ) -> None:
        self._intent_output = intent_output
        self._synthesis_text = synthesis_text
        self._fail_synthesis = fail_synthesis
        self.requests: list[LLMRequest] = []

    @property
    def provider_name(self) -> str:
        return "gemini"

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if request.response_schema is not None:
            assert self._intent_output is not None
            return LLMResponse(
                content=self._intent_output.model_dump_json(),
                provider="gemini",
                model="gemini-3.5-flash-lite",
                usage=LLMUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
                latency_ms=12.0,
            )
        if self._fail_synthesis:
            raise LLMTimeoutError("synthesis timed out", provider="gemini")
        return LLMResponse(
            content=self._synthesis_text,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            usage=LLMUsage(prompt_tokens=120, completion_tokens=40, total_tokens=160),
            latency_ms=15.0,
        )


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "app_env": "test",
        "gemini_api_key": SecretStr("unit-test-key"),
        "llm_max_retries": 0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _build_registry(
    *,
    db_provider: Any = None,
    api_provider: Any = None,
    doc_provider: Any = None,
) -> SkillRegistry:
    registry = SkillRegistry()
    registry.register(DatabaseSkill(provider=db_provider or SyntheticDatabaseDataProvider()))
    registry.register(APISkill(provider=api_provider or SyntheticAPIDataProvider()))
    registry.register(DocumentSkill(provider=doc_provider or SyntheticDocumentDataProvider()))
    registry.register(BusinessSkill())
    return registry


def test_settings_separates_demo_and_production_permissions() -> None:
    """Production and staging must never inherit agent_demo_permissions."""
    demo_list = ["db:read", "api:read", "documents:read", "business:execute"]

    dev_settings = _make_settings(app_env="development", agent_demo_permissions=demo_list)
    assert dev_settings.resolve_agent_permissions() == frozenset(demo_list)

    for restricted_env in ("production", "staging", "test"):
        env_settings = _make_settings(
            app_env=restricted_env,
            agent_demo_permissions=demo_list,
            agent_granted_permissions=[],
        )
        assert env_settings.resolve_agent_permissions() == frozenset()

    prod_explicit = _make_settings(
        app_env="production",
        agent_demo_permissions=demo_list,
        agent_granted_permissions=["db:read"],
    )
    assert prod_explicit.resolve_agent_permissions() == frozenset({"db:read"})


def test_skill_selector_maps_all_intents_deterministically() -> None:
    """SkillSelector maps intents to plans cleanly without invoking skills or LLM."""
    registry = _build_registry()
    selector = SkillSelector(registry)

    db_intent = IntentDetectionResult(
        normalized_query="Show Rohit's pending projects.",
        intent=IntentName.GET_PROJECTS,
        entities=IntentEntities(employee_name="Rohit", project_status="pending"),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.95,
        is_low_confidence=False,
    )
    plan_db = selector.select(db_intent)
    assert plan_db.action == "execute"
    assert [s.skill_name for s in plan_db.steps] == ["database"]

    api_intent = IntentDetectionResult(
        normalized_query="Customer activity for Acme Corp",
        intent=IntentName.GET_CUSTOMER_ACTIVITY,
        entities=IntentEntities(customer_name="Acme Corp"),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.95,
        is_low_confidence=False,
    )
    assert [s.skill_name for s in selector.select(api_intent).steps] == ["api"]

    doc_intent = IntentDetectionResult(
        normalized_query="Search leave policy",
        intent=IntentName.SEARCH_DOCUMENTS,
        entities=IntentEntities(policy_topic="leave policy"),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.95,
        is_low_confidence=False,
    )
    assert [s.skill_name for s in selector.select(doc_intent).steps] == ["document"]

    multi_intent = IntentDetectionResult(
        normalized_query="Compare Rohit's projects with project allocation policy",
        intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
        entities=IntentEntities(
            employee_name="Rohit",
            policy_topic="project allocation policy",
        ),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.95,
        is_low_confidence=False,
    )
    multi_plan = selector.select(multi_intent)
    assert [s.skill_name for s in multi_plan.steps] == ["database", "document", "business"]
    assert multi_plan.steps[2].depends_on == ["step_1", "step_2"]


def test_plan_validator_detects_duplicates_missing_self_and_cycles_and_orders() -> None:
    """PlanValidator catches structural DAG errors and orders out-of-order steps."""
    registry = _build_registry()

    # Duplicate step_id
    with pytest.raises(PlanValidationError, match="Duplicate"):
        validate_and_order_execution_plan(
            ExecutionPlan(
                action="execute",
                intent=IntentName.GET_PROJECTS,
                reason="test",
                steps=[
                    PlannedSkillStep(step_id="s1", skill_name="database", operation="get_projects"),
                    PlannedSkillStep(step_id="s1", skill_name="document", operation="search_documents"),
                ],
            ),
            registry,
        )

    # Missing dependency
    with pytest.raises(PlanValidationError, match="missing step"):
        validate_and_order_execution_plan(
            ExecutionPlan(
                action="execute",
                intent=IntentName.GET_PROJECTS,
                reason="test",
                steps=[
                    PlannedSkillStep(
                        step_id="s1",
                        skill_name="business",
                        operation="compare_projects_with_policy",
                        depends_on=["does_not_exist"],
                    )
                ],
            ),
            registry,
        )

    # Self-dependency
    with pytest.raises(PlanValidationError, match="Self-dependency"):
        validate_and_order_execution_plan(
            ExecutionPlan(
                action="execute",
                intent=IntentName.GET_PROJECTS,
                reason="test",
                steps=[
                    PlannedSkillStep(
                        step_id="s1",
                        skill_name="database",
                        operation="get_projects",
                        depends_on=["s1"],
                    )
                ],
            ),
            registry,
        )

    # Dependency cycle
    with pytest.raises(PlanValidationError, match="cycle"):
        validate_and_order_execution_plan(
            ExecutionPlan(
                action="execute",
                intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
                reason="test",
                steps=[
                    PlannedSkillStep(
                        step_id="a",
                        skill_name="database",
                        operation="get_projects",
                        depends_on=["b"],
                    ),
                    PlannedSkillStep(
                        step_id="b",
                        skill_name="document",
                        operation="search_documents",
                        depends_on=["a"],
                    ),
                ],
            ),
            registry,
        )

    # Out-of-order DAG gets topologically sorted before execution
    ordered = validate_and_order_execution_plan(
        ExecutionPlan(
            action="execute",
            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
            reason="test",
            steps=[
                PlannedSkillStep(
                    step_id="step_3",
                    skill_name="business",
                    operation="compare_projects_with_policy",
                    depends_on=["step_1", "step_2"],
                ),
                PlannedSkillStep(step_id="step_2", skill_name="document", operation="search_documents"),
                PlannedSkillStep(step_id="step_1", skill_name="database", operation="get_projects"),
            ],
        ),
        registry,
    )
    assert [s.step_id for s in ordered] == ["step_2", "step_1", "step_3"]


def test_executor_denies_missing_and_empty_permissions_without_invoking_skill() -> None:
    """Missing or empty permissions deny execution before skill.execute is ever called."""
    invoked = False

    class SpyDatabaseSkill(DatabaseSkill):
        async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
            nonlocal invoked
            invoked = True
            return await super().execute(skill_input, context)

    registry = SkillRegistry()
    registry.register(SpyDatabaseSkill(provider=SyntheticDatabaseDataProvider()))
    executor = SkillExecutor(registry)

    plan = ExecutionPlan(
        action="execute",
        intent=IntentName.GET_PROJECTS,
        reason="test",
        steps=[
            PlannedSkillStep(
                step_id="step_1",
                skill_name="database",
                operation="get_projects",
                arguments={"operation": "get_projects"},
            )
        ],
    )

    # Empty default ExecutionContext -> deny-by-default
    empty_ctx = ExecutionContext(request_id="req-empty-perms")
    bundle = asyncio.run(executor.execute(plan, empty_ctx))
    assert invoked is False
    assert bundle.trace.overall_status == "denied"
    assert bundle.trace.steps[0].status == "denied"
    assert "db:read" in (bundle.trace.steps[0].error or "")

    # Wrong permission granted -> still denied
    wrong_ctx = ExecutionContext(
        request_id="req-wrong-perms",
        granted_permissions=frozenset({"api:read"}),
    )
    bundle_wrong = asyncio.run(executor.execute(plan, wrong_ctx))
    assert invoked is False
    assert bundle_wrong.trace.overall_status == "denied"


def test_executor_skips_dependent_skill_on_upstream_failure_and_preserves_partial() -> None:
    """When step_1 fails, step_2 succeeds, step_3 is skipped, and overall_status is partial_success."""

    class FailingDatabaseProvider(SyntheticDatabaseDataProvider):
        async def get_projects(self, **_kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("Simulated database outage")

    business_invoked = False

    class SpyBusinessSkill(BusinessSkill):
        async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
            nonlocal business_invoked
            business_invoked = True
            return await super().execute(skill_input, context)

    registry = SkillRegistry()
    registry.register(DatabaseSkill(provider=FailingDatabaseProvider()))
    registry.register(APISkill(provider=SyntheticAPIDataProvider()))
    registry.register(DocumentSkill(provider=SyntheticDocumentDataProvider()))
    registry.register(SpyBusinessSkill())

    selector = SkillSelector(registry)
    executor = SkillExecutor(registry)

    intent_result = IntentDetectionResult(
        normalized_query="Compare Rohit's projects with the project allocation policy.",
        intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
        entities=IntentEntities(
            employee_name="Rohit",
            policy_topic="project allocation policy",
        ),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.95,
        is_low_confidence=False,
    )
    plan = selector.select(intent_result)
    ctx = ExecutionContext(
        request_id="req-partial",
        granted_permissions=frozenset({"db:read", "documents:read", "business:execute"}),
    )

    bundle = asyncio.run(executor.execute(plan, ctx))
    assert business_invoked is False
    assert bundle.trace.overall_status == "partial_success"
    statuses = {s.step_id: s.status for s in bundle.trace.steps}
    assert statuses == {"step_1": "failed", "step_2": "success", "step_3": "skipped"}
    assert "step_1" in bundle.results_by_step or "step_2" in bundle.results_by_step
    assert "step_2" in bundle.results_by_step
    assert "step_3" not in bundle.results_by_step


def test_agent_executes_multi_skill_comparison_and_grounded_synthesis() -> None:
    """SkillBasedAgent executes database + document -> business and synthesizes grounded output."""
    provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
            entities=IntentEntities(
                employee_name="Rohit",
                policy_topic="project allocation policy",
            ),
            confidence=0.97,
            classification_summary="Compare Rohit's projects with project allocation policy.",
        ),
        synthesis_text=(
            "Based on synthetic demonstration records, Rohit has 2 active/pending projects "
            "(1 pending), which is compliant with Synthetic_Project_Allocation_Policy.pdf."
        ),
    )
    settings = _make_settings()
    llm_service = LLMService(provider=provider, settings=settings)
    intent_service = IntentService(llm_service=llm_service, settings=settings)
    registry = _build_registry()
    agent = SkillBasedAgent(
        intent_service=intent_service,
        llm_service=llm_service,
        registry=registry,
        settings=settings,
    )

    ctx = ExecutionContext(
        request_id="req-multi",
        granted_permissions=frozenset({"db:read", "documents:read", "business:execute"}),
    )
    result = asyncio.run(
        agent.handle_query("Compare Rohit's projects with the project allocation policy.", ctx)
    )

    assert result.status == "completed"
    assert result.selected_skills == ["database", "document", "business"]
    assert result.execution_trace.overall_status == "success"
    assert len(result.sources) >= 2
    assert result.used_synthesis_fallback is False
    # Verify untrusted data delimiter was sent in synthesis prompt
    assert "<untrusted_retrieved_data>" in provider.requests[1].messages[1].content


def test_agent_uses_deterministic_fallback_when_synthesis_fails_and_reports_partial() -> None:
    """When Gemini synthesis fails on partial execution, fallback reports incomplete comparison."""

    class FailingDocProvider(SyntheticDocumentDataProvider):
        async def search_documents(self, **_kwargs: Any) -> list[dict[str, Any]]:
            raise RuntimeError("Doc index offline")

    provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
            entities=IntentEntities(
                employee_name="Rohit",
                policy_topic="project allocation policy",
            ),
            confidence=0.94,
        ),
        fail_synthesis=True,
    )
    settings = _make_settings()
    llm_service = LLMService(provider=provider, settings=settings)
    intent_service = IntentService(llm_service=llm_service, settings=settings)
    registry = _build_registry(doc_provider=FailingDocProvider())
    agent = SkillBasedAgent(
        intent_service=intent_service,
        llm_service=llm_service,
        registry=registry,
        settings=settings,
    )

    ctx = ExecutionContext(
        request_id="req-fallback",
        granted_permissions=frozenset({"db:read", "documents:read", "business:execute"}),
    )
    result = asyncio.run(
        agent.handle_query("Compare Rohit's projects with the project allocation policy.", ctx)
    )

    assert result.status == "partial"
    assert result.used_synthesis_fallback is True
    assert result.execution_trace.overall_status == "partial_success"
    assert "Partial execution notice" in result.answer
    assert "business (skipped" in result.answer


def test_agent_handles_clarification_and_unsupported_without_running_skills() -> None:
    """Clarification and unsupported queries return no_op traces with zero skill runs."""
    registry = _build_registry()

    # Clarification flow
    clarify_provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_PROJECTS,
            entities=IntentEntities(project_status="pending"),
            required_parameters_missing=["employee_name"],
            requires_clarification=True,
            clarification_question="Whose pending projects would you like to see?",
            confidence=0.92,
        )
    )
    settings = _make_settings()
    llm_c = LLMService(provider=clarify_provider, settings=settings)
    agent_c = SkillBasedAgent(
        intent_service=IntentService(llm_service=llm_c, settings=settings),
        llm_service=llm_c,
        registry=registry,
        settings=settings,
    )
    res_c = asyncio.run(
        agent_c.handle_query(
            "Show his pending projects.",
            ExecutionContext(request_id="req-clarify", granted_permissions=frozenset({"db:read"})),
        )
    )
    assert res_c.status == "clarification_required"
    assert res_c.selected_skills == []
    assert res_c.execution_trace.overall_status == "no_op"
    assert res_c.clarification_question == "Whose pending projects would you like to see?"

    # Unsupported flow
    unsup_provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.UNSUPPORTED,
            is_supported=False,
            confidence=0.99,
        )
    )
    llm_u = LLMService(provider=unsup_provider, settings=settings)
    agent_u = SkillBasedAgent(
        intent_service=IntentService(llm_service=llm_u, settings=settings),
        llm_service=llm_u,
        registry=registry,
        settings=settings,
    )
    res_u = asyncio.run(
        agent_u.handle_query(
            "Book me a flight to Paris",
            ExecutionContext(request_id="req-unsup", granted_permissions=frozenset({"db:read"})),
        )
    )
    assert res_u.status == "unsupported"
    assert res_u.selected_skills == []
    assert res_u.execution_trace.overall_status == "no_op"
