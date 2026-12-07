"""Metadata-driven deterministic SkillSelector.

SkillSelector discovers enabled skills from an immutable SkillRegistrySnapshot
without hardcoded skill names, priority overrides, or executing any skill.
"""

from typing import Any

from app.agent.plan_validator import validate_and_order_execution_plan
from app.agent.schemas import (
    ExecutionPlan,
    PlannedSkillStep,
    PlanValidationError,
    StepInputBinding,
)
from app.intent.schemas import IntentDetectionResult, IntentName
from app.skills.base import BaseSkill
from app.skills.registry import ReadOnlySkillView, SkillRegistry, SkillRegistrySnapshot
from app.skills.schemas import SkillOperationSpec


class SkillSelector:
    """Deterministically map validated intent outputs to metadata-driven ExecutionPlans."""

    def __init__(self, registry: SkillRegistry) -> None:
        self._registry = registry

    def select(
        self,
        intent_result: IntentDetectionResult,
        snapshot: SkillRegistrySnapshot | None = None,
    ) -> ExecutionPlan:
        """Create and validate an ExecutionPlan using an immutable registry snapshot."""
        active_snapshot = snapshot or self._registry.snapshot()

        # Phase 6 Guardrails hook: intent & scope validation before skill selection.
        if not intent_result.is_supported or intent_result.intent == IntentName.UNSUPPORTED:
            return ExecutionPlan(
                action="reject_unsupported",
                intent=intent_result.intent,
                steps=[],
                reason="Request is outside the assistant's supported enterprise scope.",
            )

        if intent_result.requires_clarification or intent_result.intent == IntentName.AMBIGUOUS:
            return ExecutionPlan(
                action="clarify",
                intent=intent_result.intent,
                steps=[],
                reason="Required information is missing or query is ambiguous.",
            )

        if intent_result.intent == IntentName.GENERAL_CONVERSATION:
            return ExecutionPlan(
                action="respond_direct",
                intent=intent_result.intent,
                steps=[],
                reason="General conversational or capability inquiry requires no data skill.",
            )

        candidates = active_snapshot.find_by_intent(intent_result.intent, enabled_only=True)
        if not candidates:
            return ExecutionPlan(
                action="unavailable",
                intent=intent_result.intent,
                steps=[],
                reason=(
                    f"No enabled skill is currently available for supported intent "
                    f"'{intent_result.intent.value}'."
                ),
            )

        # Deterministic selection: highest priority (lowest number), tie-broken by skill name.
        primary_skill = candidates[0]

        try:
            steps = self._build_plan_steps(
                primary_skill=primary_skill,
                intent_result=intent_result,
                snapshot=active_snapshot,
            )
        except PlanValidationError as exc:
            return ExecutionPlan(
                action="unavailable",
                intent=intent_result.intent,
                steps=[],
                reason=str(exc)[:300],
            )

        plan = ExecutionPlan(
            action="execute",
            intent=intent_result.intent,
            steps=steps,
            reason=(
                f"Selected '{primary_skill.name}' (priority={primary_skill.priority}) "
                f"for intent '{intent_result.intent.value}'."
            ),
        )
        validate_and_order_execution_plan(plan, active_snapshot)
        return plan

    def _build_plan_steps(
        self,
        *,
        primary_skill: BaseSkill | ReadOnlySkillView,
        intent_result: IntentDetectionResult,
        snapshot: SkillRegistrySnapshot,
    ) -> list[PlannedSkillStep]:
        """Resolve explicit skill dependencies recursively into an ordered DAG plan."""
        intent = intent_result.intent
        ordered_skills: list[BaseSkill | ReadOnlySkillView] = []
        visiting: set[str] = set()
        step_id_by_skill: dict[str, str] = {}

        def visit(skill: BaseSkill | ReadOnlySkillView) -> None:
            skill_key = skill.name.strip().lower()
            if skill_key in step_id_by_skill:
                return
            if skill_key in visiting:
                raise PlanValidationError(
                    f"Circular skill dependency detected involving '{skill_key}'."
                )

            spec = skill.operations.get(intent)
            if spec is None:
                raise PlanValidationError(
                    f"Skill '{skill_key}' has no operation specification for '{intent.value}'."
                )

            visiting.add(skill_key)
            for dep_name in spec.depends_on_skills:
                dep_key = dep_name.strip().lower()
                if not snapshot.has_skill(dep_key) or not snapshot.is_enabled(dep_key):
                    raise PlanValidationError(
                        f"Required dependency skill '{dep_key}' for '{skill_key}' is unavailable."
                    )
                dep_skill = snapshot.get(dep_key)
                if intent not in dep_skill.operations:
                    raise PlanValidationError(
                        f"Dependency skill '{dep_key}' does not support intent '{intent.value}'."
                    )
                visit(dep_skill)
            visiting.remove(skill_key)

            step_id = f"step_{len(ordered_skills) + 1}"
            step_id_by_skill[skill_key] = step_id
            ordered_skills.append(skill)

        visit(primary_skill)

        steps: list[PlannedSkillStep] = []
        for skill in ordered_skills:
            skill_key = skill.name.strip().lower()
            spec = skill.operations[intent]
            step_id = step_id_by_skill[skill_key]
            arguments = self._build_arguments(spec, intent_result)
            depends_on = [
                step_id_by_skill[dep.strip().lower()] for dep in spec.depends_on_skills
            ]
            bindings = [
                StepInputBinding(
                    from_step_id=step_id_by_skill[b.source_skill.strip().lower()],
                    source_skill=b.source_skill.strip().lower(),
                    source_operation=b.source_operation,
                    source_output_field=b.source_output_field,
                    target_input_field=b.target_input_field,
                )
                for b in spec.input_bindings
            ]
            steps.append(
                PlannedSkillStep(
                    step_id=step_id,
                    skill_name=skill_key,
                    operation=spec.operation,
                    arguments=arguments,
                    depends_on=depends_on,
                    input_bindings=bindings,
                )
            )
        return steps

    @staticmethod
    def _build_arguments(
        spec: SkillOperationSpec,
        intent_result: IntentDetectionResult,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"operation": spec.operation}
        for entity_field, target_arg in spec.entity_arg_map.items():
            args[target_arg] = getattr(intent_result.entities, entity_field)
        if spec.query_fallback_arg and args.get(spec.query_fallback_arg) is None:
            args[spec.query_fallback_arg] = intent_result.normalized_query
        return args
