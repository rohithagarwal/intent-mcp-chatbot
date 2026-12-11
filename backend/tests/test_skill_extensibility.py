"""Comprehensive tests for Phase 4 skill extensibility, validation, snapshots, and routing."""

import asyncio
from typing import Annotated, Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.agent.orchestrator import SkillBasedAgent
from app.agent.schemas import ExecutionPlan, PlannedSkillStep, PlanValidationError
from app.agent.selector import SkillSelector
from app.config import Settings
from app.intent.schemas import IntentDetectionResult, IntentEntities, IntentName, LLMIntentOutput
from app.main import build_default_skill_registry, create_app
from app.services.intent_service import IntentService
from app.services.llm_service import LLMService
from app.skills.base import (
    BaseSkill,
    DuplicateSkillError,
    SkillConfigurationError,
    SkillDependencyError,
    SkillNotFoundError,
    SkillRegistrationError,
)
from app.skills.registry import SkillRegistry
from app.skills.schemas import (
    ExecutionContext,
    InputBinding,
    ProjectRecord,
    SkillOperationSpec,
    SkillResult,
)
from tests.test_agent_orchestrator import ScriptedLLMProvider


class _SimpleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    employee_name: str | None = None
    employee_id: str | None = None


class _SimpleOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[str] = Field(default_factory=list)
    nullable_text: str | None = None
    count: int = 0


class _StrictConsumerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    required_items: list[ProjectRecord]
    strict_text: str = "default"


class _DynamicEmployeeSkill(BaseSkill):
    """5th custom skill added purely via registry without touching agent/executor/selector."""

    def __init__(
        self,
        *,
        skill_name: str = "hr_directory",
        prio: int = 10,
        call_log: list[str] | None = None,
    ) -> None:
        self._name = skill_name
        self._priority = prio
        self._call_log = call_log

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "High-priority custom employee directory skill."

    @property
    def priority(self) -> int:
        return self._priority

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return (IntentName.GET_EMPLOYEE_DETAILS,)

    @property
    def operations(self) -> dict[IntentName, SkillOperationSpec]:
        return {
            IntentName.GET_EMPLOYEE_DETAILS: SkillOperationSpec(
                operation="lookup_directory",
                entity_arg_map={
                    "employee_name": "employee_name",
                    "employee_id": "employee_id",
                },
            )
        }

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("hr:read",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return _SimpleInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return _SimpleOutput

    async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
        del context
        if self._call_log is not None:
            self._call_log.append(self.name)
        validated = _SimpleInput.model_validate(skill_input)
        out = _SimpleOutput(records=[f"directory:{validated.employee_name}"], count=1)
        return SkillResult(
            skill_name=self.name,
            operation=validated.operation,
            summary=f"Custom skill '{self.name}' matched {validated.employee_name}.",
            data=out.model_dump(mode="json"),
            sources=[f"custom_skill:{self.name}"],
            is_synthetic=True,
        )


def test_registry_register_unregister_enable_disable_and_unknown_config() -> None:
    """Registry handles lifecycle safely and rejects unknown configured skill names."""
    registry = build_default_skill_registry()
    assert [m.name for m in registry.list_metadata()] == [
        "api",
        "business",
        "database",
        "document",
        "email_assistant",
        "report_generation",
        "timesheet",
    ]

    # Cannot unregister 'database' while 'business' depends on it unless force=True
    with pytest.raises(SkillDependencyError):
        registry.unregister("database")

    # Register & unregister an independent 5th skill cleanly
    custom = _DynamicEmployeeSkill()
    registry.register(custom)
    assert registry.has_skill("hr_directory")
    registry.unregister("hr_directory")
    assert not registry.has_skill("hr_directory")

    with pytest.raises(SkillNotFoundError):
        registry.unregister("hr_directory")

    # Enable / disable controls
    registry.disable("api")
    assert not registry.is_enabled("api")
    assert any(m.name == "api" and not m.enabled for m in registry.list_metadata(include_disabled=True))
    assert all(m.name != "api" for m in registry.list_metadata(include_disabled=False))

    registry.enable("api")
    assert registry.is_enabled("api")

    # Unknown skill names in trusted configuration fail fast
    with pytest.raises(SkillConfigurationError, match="skills_disabled"):
        registry.apply_configuration(disabled_skills=["typo_skill"])

    with pytest.raises(SkillConfigurationError, match="skills_enabled"):
        registry.apply_configuration(enabled_skills=["database", "missing_skill"])


def test_registry_rejects_invalid_skill_contracts() -> None:
    """Registration rejects non-BaseSkill, invalid names, bad schemas, and non-skill intents."""
    registry = SkillRegistry()

    with pytest.raises(SkillRegistrationError):
        registry.register("not-a-skill")  # type: ignore[arg-type]

    class BadNameSkill(_DynamicEmployeeSkill):
        @property
        def name(self) -> str:
            return "Invalid Name!"

    with pytest.raises(SkillRegistrationError):
        registry.register(BadNameSkill())

    class BadSchemaSkill(_DynamicEmployeeSkill):
        @property
        def input_schema(self) -> type[BaseModel]:
            return dict  # type: ignore[return-value]

    with pytest.raises(SkillRegistrationError):
        registry.register(BadSchemaSkill())

    class BadIntentSkill(_DynamicEmployeeSkill):
        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.UNSUPPORTED,)

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {IntentName.UNSUPPORTED: SkillOperationSpec(operation="bad")}

    with pytest.raises(SkillRegistrationError):
        registry.register(BadIntentSkill())

    class WildcardPermSkill(_DynamicEmployeeSkill):
        @property
        def required_permissions(self) -> tuple[str, ...]:
            return ("*",)

    with pytest.raises(SkillRegistrationError):
        registry.register(WildcardPermSkill())

    class UnmappedRequiredFieldInput(BaseModel):
        operation: str
        employee_name: str | None = None
        employee_id: str | None = None
        secret_required_arg: str  # no entity map, no binding, no default

    class UnmappedSkill(_DynamicEmployeeSkill):
        @property
        def input_schema(self) -> type[BaseModel]:
            return UnmappedRequiredFieldInput

    with pytest.raises(SkillRegistrationError, match="secret_required_arg"):
        registry.register(UnmappedSkill())


def test_priority_selection_and_name_tie_breaker_executes_single_winner() -> None:
    """Multiple skills for one intent pick highest priority, tie-broken by name, never all."""
    call_log: list[str] = []
    registry = build_default_skill_registry()
    # Both have priority=25 (higher than DatabaseSkill's 100); 'alpha_dir' beats 'zeta_dir'
    registry.register(_DynamicEmployeeSkill(skill_name="zeta_dir", prio=25, call_log=call_log))
    registry.register(_DynamicEmployeeSkill(skill_name="alpha_dir", prio=25, call_log=call_log))
    registry.validate_all()

    settings = Settings(app_env="test", gemini_api_key=SecretStr("unit-key"), llm_max_retries=0)
    provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_EMPLOYEE_DETAILS,
            entities=IntentEntities(employee_name="Rohit"),
            confidence=0.95,
        )
    )
    llm = LLMService(provider=provider, settings=settings)
    agent = SkillBasedAgent(
        intent_service=IntentService(llm, settings),
        llm_service=llm,
        registry=registry,
        settings=settings,
    )

    res = asyncio.run(
        agent.handle_query(
            "Find employee details of Rohit",
            ExecutionContext(
                request_id="req-tiebreak",
                granted_permissions=frozenset({"hr:read", "db:read"}),
            ),
        )
    )

    assert res.status == "completed"
    assert res.selected_skills == ["alpha_dir"]
    assert call_log == ["alpha_dir"]


def test_startup_validation_catches_all_invalid_binding_and_cycle_conditions() -> None:
    """validate_all() catches missing source skills, missing fields, bad types, nullables, and cycles."""

    def _register_pair(consumer_ops: dict[IntentName, SkillOperationSpec], consumer_in: type[BaseModel]) -> SkillRegistry:
        reg = SkillRegistry()

        class SourceSkill(_DynamicEmployeeSkill):
            @property
            def name(self) -> str:
                return "source_skill"

            @property
            def supported_intents(self) -> tuple[IntentName, ...]:
                return (IntentName.GET_PROJECTS,)

            @property
            def operations(self) -> dict[IntentName, SkillOperationSpec]:
                return {IntentName.GET_PROJECTS: SkillOperationSpec(operation="emit_data")}

        class ConsumerSkill(_DynamicEmployeeSkill):
            @property
            def name(self) -> str:
                return "consumer_skill"

            @property
            def priority(self) -> int:
                return 20

            @property
            def supported_intents(self) -> tuple[IntentName, ...]:
                return (IntentName.GET_PROJECTS,)

            @property
            def operations(self) -> dict[IntentName, SkillOperationSpec]:
                return consumer_ops

            @property
            def input_schema(self) -> type[BaseModel]:
                return consumer_in

        reg.register(SourceSkill())
        reg.register(ConsumerSkill())
        return reg

    # 1. Missing source skill dependency
    reg_missing_dep = _register_pair(
        {
            IntentName.GET_PROJECTS: SkillOperationSpec(
                operation="consume",
                depends_on_skills=("nonexistent_skill",),
            )
        },
        _SimpleInput,
    )
    with pytest.raises(SkillDependencyError, match="unregistered skill"):
        reg_missing_dep.validate_all()

    # 2. Missing source operation
    reg_bad_op = _register_pair(
        {
            IntentName.GET_PROJECTS: SkillOperationSpec(
                operation="consume",
                depends_on_skills=("source_skill",),
                input_bindings=(
                    InputBinding(
                        source_skill="source_skill",
                        source_operation="wrong_op",
                        source_output_field="records",
                        target_input_field="required_items",
                    ),
                ),
            )
        },
        _StrictConsumerInput,
    )
    with pytest.raises(SkillDependencyError, match="missing operation"):
        reg_bad_op.validate_all()

    # 3. Missing source output field
    reg_bad_field = _register_pair(
        {
            IntentName.GET_PROJECTS: SkillOperationSpec(
                operation="consume",
                depends_on_skills=("source_skill",),
                input_bindings=(
                    InputBinding(
                        source_skill="source_skill",
                        source_operation="emit_data",
                        source_output_field="no_such_field",
                        target_input_field="required_items",
                    ),
                ),
            )
        },
        _StrictConsumerInput,
    )
    with pytest.raises(SkillDependencyError, match="Source output field"):
        reg_bad_field.validate_all()

    # 4. Incompatible field types (list[str] -> list[ProjectRecord])
    reg_bad_type = _register_pair(
        {
            IntentName.GET_PROJECTS: SkillOperationSpec(
                operation="consume",
                depends_on_skills=("source_skill",),
                input_bindings=(
                    InputBinding(
                        source_skill="source_skill",
                        source_operation="emit_data",
                        source_output_field="records",
                        target_input_field="required_items",
                    ),
                ),
            )
        },
        _StrictConsumerInput,
    )
    with pytest.raises(SkillDependencyError, match="Incompatible binding types"):
        reg_bad_type.validate_all()

    # 5. Nullable source (str | None) -> non-nullable target (str)
    class ValidItemsSource(_SimpleOutput):
        items: list[ProjectRecord] = Field(default_factory=list)

    reg_nullable = SkillRegistry()

    class SrcWithNullable(_DynamicEmployeeSkill):
        @property
        def name(self) -> str:
            return "source_skill"

        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.GET_PROJECTS,)

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {IntentName.GET_PROJECTS: SkillOperationSpec(operation="emit_data")}

        @property
        def output_schema(self) -> type[BaseModel]:
            return ValidItemsSource

    class ConsumerNullable(_DynamicEmployeeSkill):
        @property
        def name(self) -> str:
            return "consumer_skill"

        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.GET_PROJECTS,)

        @property
        def input_schema(self) -> type[BaseModel]:
            return _StrictConsumerInput

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {
                IntentName.GET_PROJECTS: SkillOperationSpec(
                    operation="consume",
                    depends_on_skills=("source_skill",),
                    input_bindings=(
                        InputBinding(
                            source_skill="source_skill",
                            source_operation="emit_data",
                            source_output_field="items",
                            target_input_field="required_items",
                        ),
                        InputBinding(
                            source_skill="source_skill",
                            source_operation="emit_data",
                            source_output_field="nullable_text",
                            target_input_field="strict_text",
                        ),
                    ),
                )
            }

    reg_nullable.register(SrcWithNullable())
    reg_nullable.register(ConsumerNullable())
    with pytest.raises(SkillDependencyError, match="Incompatible binding types"):
        reg_nullable.validate_all()

    # 6. Circular skill dependencies
    reg_cycle = SkillRegistry()

    class CycleA(_DynamicEmployeeSkill):
        @property
        def name(self) -> str:
            return "cycle_a"

        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.GET_PROJECTS,)

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {
                IntentName.GET_PROJECTS: SkillOperationSpec(
                    operation="op_a", depends_on_skills=("cycle_b",)
                )
            }

    class CycleB(_DynamicEmployeeSkill):
        @property
        def name(self) -> str:
            return "cycle_b"

        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.GET_PROJECTS,)

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {
                IntentName.GET_PROJECTS: SkillOperationSpec(
                    operation="op_b", depends_on_skills=("cycle_a",)
                )
            }

    reg_cycle.register(CycleA())
    reg_cycle.register(CycleB())
    with pytest.raises(SkillDependencyError, match="Circular skill dependency"):
        reg_cycle.validate_all()


def test_disabled_or_missing_skill_returns_unavailable_not_unsupported() -> None:
    """Supported intents with disabled skills or dependencies return 'unavailable'."""
    registry = build_default_skill_registry(
        Settings(app_env="test", skills_disabled=["api", "document"])
    )
    settings = Settings(app_env="test", gemini_api_key=SecretStr("unit-key"), llm_max_retries=0)
    ctx = ExecutionContext(
        request_id="req-unavail",
        granted_permissions=frozenset({"db:read", "api:read", "documents:read", "business:execute"}),
    )

    # 1. Single-skill intent whose skill ('api') is disabled -> unavailable
    api_provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_CUSTOMER_ACTIVITY,
            entities=IntentEntities(customer_name="Acme Corp"),
            confidence=0.95,
        )
    )
    llm_api = LLMService(api_provider, settings)
    agent_api = SkillBasedAgent(IntentService(llm_api, settings), llm_api, registry, settings)
    res_api = asyncio.run(agent_api.handle_query("Show Acme Corp customer activity", ctx))
    assert res_api.status == "unavailable"
    assert res_api.execution_trace.overall_status == "unavailable"

    # 2. Composite intent whose upstream dependency ('document') is disabled -> unavailable
    comp_provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.COMPARE_PROJECTS_WITH_POLICY,
            entities=IntentEntities(employee_name="Rohit", policy_topic="project allocation policy"),
            confidence=0.95,
        )
    )
    llm_comp = LLMService(comp_provider, settings)
    agent_comp = SkillBasedAgent(IntentService(llm_comp, settings), llm_comp, registry, settings)
    res_comp = asyncio.run(
        agent_comp.handle_query("Compare Rohit's projects with project allocation policy", ctx)
    )
    assert res_comp.status == "unavailable"
    assert res_comp.execution_trace.overall_status == "unavailable"


def test_immutable_snapshot_isolates_inflight_requests_from_registry_mutations() -> None:
    """Disabling a skill after snapshot capture does not disrupt an in-flight request."""
    registry = build_default_skill_registry()
    snapshot_before = registry.snapshot()

    # Mutate live registry after snapshot
    registry.disable("database")
    assert not registry.is_enabled("database")
    # Existing snapshot still sees 'database' as enabled
    assert snapshot_before.is_enabled("database")

    # Plan & execute using snapshot_before succeeds even though live registry disabled 'database'
    selector = SkillSelector(registry)
    intent_result = IntentDetectionResult(
        normalized_query="Show all projects",
        intent=IntentName.GET_PROJECTS,
        entities=IntentEntities(),
        required_parameters_missing=[],
        requires_clarification=False,
        is_supported=True,
        confidence=0.95,
        is_low_confidence=False,
    )
    plan_from_old_snapshot = selector.select(intent_result, snapshot=snapshot_before)
    assert plan_from_old_snapshot.action == "execute"

    # New snapshot sees 'database' as disabled
    plan_from_new_snapshot = selector.select(intent_result)
    assert plan_from_new_snapshot.action == "unavailable"


def test_startup_rejects_unknown_skills_in_settings() -> None:
    """FastAPI startup fails cleanly when SKILLS_DISABLED contains an unknown skill."""
    app = create_app(
        settings=Settings(
            app_env="test",
            gemini_api_key=None,
            skills_disabled=["does_not_exist"],
        )
    )
    with pytest.raises(SkillConfigurationError):
        with TestClient(app):
            pass


def test_generic_composite_skill_runs_via_input_binding_without_core_edits() -> None:
    """A new composite skill wired via InputBinding executes without modifying core agent."""

    class ProjectAuditInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        operation: str
        employee_name: str | None = None
        loaded_projects: list[ProjectRecord] = Field(default_factory=list)

    class ProjectAuditOutput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        audited_count: int

    class CustomAuditSkill(BaseSkill):
        @property
        def name(self) -> str:
            return "project_audit"

        @property
        def description(self) -> str:
            return "Custom composite audit skill depending on database projects."

        @property
        def priority(self) -> int:
            return 10

        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.GET_PROJECTS,)

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {
                IntentName.GET_PROJECTS: SkillOperationSpec(
                    operation="audit_projects",
                    entity_arg_map={"employee_name": "employee_name"},
                    depends_on_skills=("database",),
                    input_bindings=(
                        InputBinding(
                            source_skill="database",
                            source_operation="get_projects",
                            source_output_field="projects",
                            target_input_field="loaded_projects",
                        ),
                    ),
                )
            }

        @property
        def required_permissions(self) -> tuple[str, ...]:
            return ("audit:execute",)

        @property
        def input_schema(self) -> type[BaseModel]:
            return ProjectAuditInput

        @property
        def output_schema(self) -> type[BaseModel]:
            return ProjectAuditOutput

        async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
            del context
            validated = ProjectAuditInput.model_validate(skill_input)
            out = ProjectAuditOutput(audited_count=len(validated.loaded_projects))
            return SkillResult(
                skill_name=self.name,
                operation=validated.operation,
                summary=f"Audited {out.audited_count} synthetic project(s).",
                data=out.model_dump(mode="json"),
                sources=["custom_skill:project_audit"],
                is_synthetic=True,
            )

    registry = build_default_skill_registry()
    registry.register(CustomAuditSkill())
    registry.validate_all()

    settings = Settings(app_env="test", gemini_api_key=SecretStr("unit-key"), llm_max_retries=0)
    provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_PROJECTS,
            entities=IntentEntities(employee_name="Rohit"),
            confidence=0.95,
        )
    )
    llm = LLMService(provider, settings)
    agent = SkillBasedAgent(IntentService(llm, settings), llm, registry, settings)

    res = asyncio.run(
        agent.handle_query(
            "Show Rohit's projects",
            ExecutionContext(
                request_id="req-custom-composite",
                granted_permissions=frozenset({"db:read", "audit:execute"}),
            ),
        )
    )
    assert res.status == "completed"
    assert res.selected_skills == ["database", "project_audit"]
    assert res.execution_trace.overall_status == "success"
    assert "custom_skill:project_audit" in res.sources


def test_snapshot_and_metadata_are_deeply_immutable() -> None:
    """Nested dictionaries in SkillMetadata, SkillOperationSpec, and snapshots resist mutation."""
    registry = build_default_skill_registry()
    snapshot = registry.snapshot()

    with pytest.raises(AttributeError):
        snapshot.extra_attr = "mutated"  # type: ignore[attr-defined]

    with pytest.raises(TypeError):
        snapshot._skills["database"] = None  # type: ignore[index, assignment]

    view = snapshot.get("database")
    with pytest.raises(AttributeError):
        view.priority = 1  # type: ignore[misc]

    with pytest.raises(TypeError):
        view.operations[IntentName.GET_PROJECTS] = None  # type: ignore[index, assignment]

    db_meta = next(m for m in snapshot.list_metadata() if m.name == "database")
    with pytest.raises(TypeError):
        db_meta.operations[IntentName.GET_PROJECTS] = None  # type: ignore[index, assignment]

    op_spec = db_meta.operations[IntentName.GET_PROJECTS]
    with pytest.raises(TypeError):
        op_spec.entity_arg_map["employee_name"] = "tampered"  # type: ignore[index]

    # Verify original mapping values remained intact
    assert snapshot.get("database").operations[IntentName.GET_PROJECTS].entity_arg_map["employee_name"] == "employee_name"


def test_concurrent_requests_remain_isolated_with_stateless_skills() -> None:
    """Concurrent requests with distinct permissions/inputs never bleed state across calls."""

    class ConcurrentEchoSkill(_DynamicEmployeeSkill):
        async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
            await asyncio.sleep(0.01)
            validated = _SimpleInput.model_validate(skill_input)
            return SkillResult(
                skill_name=self.name,
                operation=validated.operation,
                summary=f"Isolated result for {validated.employee_name} ({context.request_id})",
                data=_SimpleOutput(records=[f"{context.request_id}:{validated.employee_name}"], count=1).model_dump(mode="json"),
                sources=[f"custom_skill:{self.name}"],
                is_synthetic=True,
            )

    registry = build_default_skill_registry()
    registry.register(ConcurrentEchoSkill(skill_name="isolated_dir", prio=5))
    registry.validate_all()

    settings = Settings(app_env="test", gemini_api_key=SecretStr("unit-key"), llm_max_retries=0)
    provider = ScriptedLLMProvider(
        intent_output=LLMIntentOutput(
            intent=IntentName.GET_EMPLOYEE_DETAILS,
            entities=IntentEntities(employee_name="Rohit"),
            confidence=0.95,
        )
    )
    llm = LLMService(provider, settings)
    agent = SkillBasedAgent(IntentService(llm, settings), llm, registry, settings)

    async def _run_concurrent() -> tuple[Any, Any]:
        ctx_allowed = ExecutionContext(request_id="req-allowed", granted_permissions=frozenset({"hr:read"}))
        ctx_denied = ExecutionContext(request_id="req-denied", granted_permissions=frozenset())
        return await asyncio.gather(
            agent.handle_query("Find details of Rohit", ctx_allowed),
            agent.handle_query("Find details of Rohit", ctx_denied),
        )

    res_allowed, res_denied = asyncio.run(_run_concurrent())
    assert res_allowed.status == "completed"
    assert res_allowed.execution_trace.request_id == "req-allowed"
    assert res_denied.status == "denied"
    assert res_denied.execution_trace.request_id == "req-denied"


def test_safe_unregister_normal_forced_cascade_and_disabled_dependents() -> None:
    """Unregister blocks enabled dependents unless force=True, cascades disable, and allows disabled deps."""
    # 1. Forced unregister cascades disable to 'business' and 'report_generation' so no enabled skill is left broken
    reg_forced = build_default_skill_registry()
    cascaded = reg_forced.unregister("database", force=True)
    assert cascaded == ("business", "report_generation", "email_assistant")
    assert not reg_forced.has_skill("database")
    assert not reg_forced.is_enabled("business")
    assert not reg_forced.is_enabled("report_generation")
    reg_forced.validate_all()  # Succeeds cleanly with dependents safely disabled

    # Cannot re-enable 'business' while its dependency 'database' is absent
    with pytest.raises(SkillDependencyError, match="not registered"):
        reg_forced.enable("business")

    # 2. Normal unregister succeeds when dependent skills are already disabled
    reg_disabled_dep = build_default_skill_registry()
    reg_disabled_dep.disable("business")
    reg_disabled_dep.disable("report_generation")
    cascaded_none = reg_disabled_dep.unregister("database", force=False)
    assert cascaded_none == ()
    assert not reg_disabled_dep.has_skill("database")


def test_config_disabled_takes_precedence_when_skill_in_both_lists() -> None:
    """When a skill appears in both SKILLS_ENABLED and SKILLS_DISABLED, disabled wins."""
    registry = build_default_skill_registry()
    registry.apply_configuration(
        enabled_skills=["database", "api"],
        disabled_skills=["api"],
    )
    assert registry.is_enabled("database")
    assert not registry.is_enabled("api")
    assert not registry.is_enabled("document")


def test_invalid_target_input_field_and_edge_type_compatibility_cases() -> None:
    """Verify target_input_field rejection, Union, bool vs int, Annotated, tuple[T,...], and BaseModel checks."""
    # 1. Invalid target_input_field rejected on register()
    class BadTargetSkill(_DynamicEmployeeSkill):
        @property
        def name(self) -> str:
            return "bad_target"

        @property
        def supported_intents(self) -> tuple[IntentName, ...]:
            return (IntentName.GET_PROJECTS,)

        @property
        def operations(self) -> dict[IntentName, SkillOperationSpec]:
            return {
                IntentName.GET_PROJECTS: SkillOperationSpec(
                    operation="op",
                    depends_on_skills=("database",),
                    input_bindings=(
                        InputBinding(
                            source_skill="database",
                            source_operation="get_projects",
                            source_output_field="projects",
                            target_input_field="nonexistent_target_field",
                        ),
                    ),
                )
            }

    reg_bad_target = build_default_skill_registry()
    with pytest.raises(SkillDependencyError, match="nonexistent_target_field"):
        reg_bad_target.register(BadTargetSkill())

    # Helper to test validate_all() on custom source/target output/input schemas
    def _build_type_pair(src_model: type[BaseModel], tgt_model: type[BaseModel]) -> SkillRegistry:
        reg = SkillRegistry()

        class Src(_DynamicEmployeeSkill):
            @property
            def name(self) -> str:
                return "src_types"

            @property
            def supported_intents(self) -> tuple[IntentName, ...]:
                return (IntentName.GET_PROJECTS,)

            @property
            def operations(self) -> dict[IntentName, SkillOperationSpec]:
                return {IntentName.GET_PROJECTS: SkillOperationSpec(operation="emit")}

            @property
            def output_schema(self) -> type[BaseModel]:
                return src_model

        class Tgt(_DynamicEmployeeSkill):
            @property
            def name(self) -> str:
                return "tgt_types"

            @property
            def supported_intents(self) -> tuple[IntentName, ...]:
                return (IntentName.GET_PROJECTS,)

            @property
            def input_schema(self) -> type[BaseModel]:
                return tgt_model

            @property
            def operations(self) -> dict[IntentName, SkillOperationSpec]:
                return {
                    IntentName.GET_PROJECTS: SkillOperationSpec(
                        operation="consume",
                        depends_on_skills=("src_types",),
                        input_bindings=(
                            InputBinding(
                                source_skill="src_types",
                                source_operation="emit",
                                source_output_field="val",
                                target_input_field="val",
                            ),
                        ),
                    )
                }

        reg.register(Src())
        reg.register(Tgt())
        return reg

    # 2. Union compatibility: int | str -> int | str | float succeeds; int | str -> str fails
    class SrcUnion(BaseModel):
        val: int | str

    class TgtUnionWide(BaseModel):
        operation: str
        val: int | str | float

    class TgtUnionNarrow(BaseModel):
        operation: str
        val: str

    _build_type_pair(SrcUnion, TgtUnionWide).validate_all()
    with pytest.raises(SkillDependencyError, match="Incompatible binding types"):
        _build_type_pair(SrcUnion, TgtUnionNarrow).validate_all()

    # 3. bool vs int: bool -> int rejected; bool -> bool accepted
    class SrcBool(BaseModel):
        val: bool

    class TgtInt(BaseModel):
        operation: str
        val: int

    class TgtBool(BaseModel):
        operation: str
        val: bool

    _build_type_pair(SrcBool, TgtBool).validate_all()
    with pytest.raises(SkillDependencyError, match="Incompatible binding types"):
        _build_type_pair(SrcBool, TgtInt).validate_all()

    # 4. Annotated[str, ...] -> str supported cleanly
    class SrcAnnotated(BaseModel):
        val: list[Annotated[str, "tag"]]

    class TgtPlainList(BaseModel):
        operation: str
        val: list[str]

    _build_type_pair(SrcAnnotated, TgtPlainList).validate_all()

    # 5. Variadic tuple[str, ...] explicitly rejected with actionable error
    class SrcVariadicTuple(BaseModel):
        val: tuple[str, ...]

    class TgtVariadicTuple(BaseModel):
        operation: str
        val: tuple[str, ...]

    with pytest.raises(SkillDependencyError, match="Variadic tuple"):
        _build_type_pair(SrcVariadicTuple, TgtVariadicTuple).validate_all()

    # 6. Structural BaseModel duck-typing explicitly rejected
    class ModelA(BaseModel):
        x: str

    class ModelB(BaseModel):
        x: str

    class SrcModelA(BaseModel):
        val: ModelA

    class TgtModelB(BaseModel):
        operation: str
        val: ModelB

    with pytest.raises(SkillDependencyError, match="Structural BaseModel"):
        _build_type_pair(SrcModelA, TgtModelB).validate_all()
