"""Deterministic validation and topological ordering for ExecutionPlan graphs."""

from collections import deque

from app.agent.schemas import ExecutionPlan, PlannedSkillStep, PlanValidationError
from app.skills.registry import SkillRegistry, SkillRegistrySnapshot


def validate_and_order_execution_plan(
    plan: ExecutionPlan,
    registry: SkillRegistry | SkillRegistrySnapshot,
) -> list[PlannedSkillStep]:
    """Validate step IDs, enabled skills, dependencies, and DAG acyclicity.

    Returns steps in a deterministic topological execution order.
    """
    steps_by_id: dict[str, PlannedSkillStep] = {}
    original_index: dict[str, int] = {}

    for idx, step in enumerate(plan.steps):
        if step.step_id in steps_by_id:
            raise PlanValidationError(f"Duplicate step_id '{step.step_id}' in execution plan.")
        if not registry.has_skill(step.skill_name):
            raise PlanValidationError(
                f"Skill '{step.skill_name}' referenced by step '{step.step_id}' is not registered."
            )
        if not registry.is_enabled(step.skill_name):
            raise PlanValidationError(
                f"Skill '{step.skill_name}' referenced by step '{step.step_id}' is disabled."
            )
        steps_by_id[step.step_id] = step
        original_index[step.step_id] = idx

    in_degree: dict[str, int] = {step_id: 0 for step_id in steps_by_id}
    dependents: dict[str, list[str]] = {step_id: [] for step_id in steps_by_id}

    for step in plan.steps:
        seen_deps: set[str] = set()
        for dep_id in step.depends_on:
            if dep_id == step.step_id:
                raise PlanValidationError(
                    f"Self-dependency detected on step '{step.step_id}'."
                )
            if dep_id not in steps_by_id:
                raise PlanValidationError(
                    f"Step '{step.step_id}' depends on missing step '{dep_id}'."
                )
            if dep_id not in seen_deps:
                seen_deps.add(dep_id)
                in_degree[step.step_id] += 1
                dependents[dep_id].append(step.step_id)

        for binding in step.input_bindings:
            if binding.from_step_id not in seen_deps:
                raise PlanValidationError(
                    f"Step '{step.step_id}' binds input from '{binding.from_step_id}' "
                    "without declaring it in depends_on."
                )

    ready: deque[str] = deque(
        sorted(
            (step_id for step_id, deg in in_degree.items() if deg == 0),
            key=lambda sid: original_index[sid],
        )
    )
    ordered_steps: list[PlannedSkillStep] = []

    while ready:
        current_id = ready.popleft()
        ordered_steps.append(steps_by_id[current_id])

        newly_ready: list[str] = []
        for dependent_id in dependents[current_id]:
            in_degree[dependent_id] -= 1
            if in_degree[dependent_id] == 0:
                newly_ready.append(dependent_id)

        for sid in sorted(newly_ready, key=lambda s: original_index[s]):
            ready.append(sid)

    if len(ordered_steps) != len(plan.steps):
        raise PlanValidationError("Dependency cycle detected in execution plan.")

    return ordered_steps
