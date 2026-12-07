"""Generic SkillExecutor running ExecutionPlans over immutable registry snapshots."""

import time
import uuid
from typing import Any, Literal

from pydantic import ValidationError

from app.agent.plan_validator import validate_and_order_execution_plan
from app.agent.schemas import (
    ExecutionBundle,
    ExecutionPlan,
    ExecutionTrace,
    PlannedSkillStep,
    SkillExecutionRecord,
)
from app.config import Settings
from app.guardrails.exceptions import GuardrailConfigurationError
from app.guardrails.schemas import (
    GuardrailAction,
    GuardrailCategory,
    GuardrailCheckRecord,
    GuardrailSummary,
)
from app.guardrails.service import GuardrailsService
from app.mcp.exceptions import MCPBackpressureError
from app.skills.base import SkillExecutionError
from app.skills.context import reset_execution_context, set_execution_context
from app.skills.registry import SkillRegistry, SkillRegistrySnapshot
from app.skills.schemas import ExecutionContext, SkillResult
from app.utils.logging import get_logger


class SkillExecutor:
    """Executes planned skills in topological order with deny-by-default permissions."""

    def __init__(
        self,
        registry: SkillRegistry,
        *,
        guardrails: GuardrailsService | None = None,
        settings: Settings | None = None,
        require_guardrails: bool = False,
    ) -> None:
        is_prod = settings is not None and settings.app_env == "production"
        if (require_guardrails or is_prod) and guardrails is None:
            raise GuardrailConfigurationError(
                "SkillExecutor requires an explicit GuardrailsService instance in production."
            )
        self._registry = registry
        self._guardrails = guardrails
        self._logger = get_logger("app.agent.executor")

    @property
    def guardrails(self) -> GuardrailsService | None:
        """Return the configured GuardrailsService instance, if any."""
        return self._guardrails

    async def execute(
        self,
        plan: ExecutionPlan,
        context: ExecutionContext,
        snapshot: SkillRegistrySnapshot | None = None,
    ) -> ExecutionBundle:
        """Validate and run an ExecutionPlan against an immutable registry snapshot."""
        active_snapshot = snapshot or self._registry.snapshot()
        trace_id = str(uuid.uuid4())
        overall_start = time.perf_counter()

        if plan.action == "unavailable":
            trace = ExecutionTrace(
                trace_id=trace_id,
                request_id=context.request_id,
                intent=plan.intent,
                action="unavailable",
                selected_skills=[],
                steps=[],
                sources=[],
                total_latency_ms=0.0,
                overall_status="unavailable",
                guardrails=GuardrailSummary(final_action="allow") if self._guardrails else None,
            )
            return ExecutionBundle(results_by_step={}, trace=trace)

        if plan.action == "blocked":
            trace = ExecutionTrace(
                trace_id=trace_id,
                request_id=context.request_id,
                intent=plan.intent,
                action="blocked",
                selected_skills=[],
                steps=[],
                sources=[],
                total_latency_ms=0.0,
                overall_status="blocked",
                guardrails=(
                    GuardrailSummary(final_action="block", blocked_stage="input")
                    if self._guardrails
                    else None
                ),
            )
            return ExecutionBundle(results_by_step={}, trace=trace)

        if plan.action != "execute" or not plan.steps:
            trace = ExecutionTrace(
                trace_id=trace_id,
                request_id=context.request_id,
                intent=plan.intent,
                action=plan.action,
                selected_skills=[],
                steps=[],
                sources=[],
                total_latency_ms=0.0,
                overall_status="no_op",
                guardrails=GuardrailSummary(final_action="allow") if self._guardrails else None,
            )
            return ExecutionBundle(results_by_step={}, trace=trace)

        ordered_steps = validate_and_order_execution_plan(plan, active_snapshot)
        selected_skills = list(dict.fromkeys(step.skill_name for step in ordered_steps))

        step_records: list[SkillExecutionRecord] = []
        statuses_by_step: dict[str, str] = {}
        results_by_step: dict[str, SkillResult] = {}
        step_checks: list[GuardrailCheckRecord] = []
        step_pii_redactions = 0
        step_secret_findings = 0
        step_retrieval_sanitizations = 0
        blocked_categories: list[GuardrailCategory] = []

        for step in ordered_steps:
            failed_dep = self._find_unsatisfied_dependency(step, statuses_by_step)
            if failed_dep is not None:
                dep_id, dep_status = failed_dep
                statuses_by_step[step.step_id] = "skipped"
                step_records.append(
                    SkillExecutionRecord(
                        step_id=step.step_id,
                        skill_name=step.skill_name,
                        operation=step.operation,
                        status="skipped",
                        depends_on=list(step.depends_on),
                        latency_ms=0.0,
                        sources=[],
                        error=(
                            f"Skipped because required upstream step '{dep_id}' "
                            f"did not succeed (status={dep_status})."
                        ),
                    )
                )
                continue

            skill = active_snapshot.get(step.skill_name)

            # Phase 6 Guardrails hook: permission & policy validation before execution.
            missing_permissions = sorted(
                set(skill.required_permissions) - set(context.granted_permissions)
            )
            if missing_permissions:
                statuses_by_step[step.step_id] = "denied"
                step_records.append(
                    SkillExecutionRecord(
                        step_id=step.step_id,
                        skill_name=step.skill_name,
                        operation=step.operation,
                        status="denied",
                        depends_on=list(step.depends_on),
                        latency_ms=0.0,
                        sources=[],
                        error=(
                            "Execution denied: missing required permission(s) "
                            + ", ".join(missing_permissions)
                            + "."
                        ),
                    )
                )
                continue

            step_start = time.perf_counter()
            try:
                resolved_args = self._resolve_step_arguments(step, results_by_step)
                input_schema = skill.resolve_operation_input_schema(plan.intent)
                output_schema = skill.resolve_operation_output_schema(plan.intent)
                validated_input = input_schema.model_validate(resolved_args)
                ctx_token = set_execution_context(context)
                try:
                    result = await skill.execute(validated_input, context)
                finally:
                    reset_execution_context(ctx_token)
                output_schema.model_validate(result.data)
            except MCPBackpressureError:
                raise
            except (ValidationError, SkillExecutionError) as exc:
                step_latency = round((time.perf_counter() - step_start) * 1000, 2)
                statuses_by_step[step.step_id] = "failed"
                error_msg = (
                    str(exc)[:280]
                    if isinstance(exc, SkillExecutionError)
                    else f"Skill input/output validation failed for '{step.skill_name}'."
                )
                if self._guardrails is not None:
                    error_msg = self._guardrails.sanitize_trace_text(
                        error_msg,
                        stage="retrieval_step",
                    )[:300]
                step_records.append(
                    SkillExecutionRecord(
                        step_id=step.step_id,
                        skill_name=step.skill_name,
                        operation=step.operation,
                        status="failed",
                        depends_on=list(step.depends_on),
                        latency_ms=step_latency,
                        sources=[],
                        error=error_msg,
                    )
                )
                continue
            except Exception:  # noqa: BLE001 - sanitize unexpected skill exceptions
                step_latency = round((time.perf_counter() - step_start) * 1000, 2)
                statuses_by_step[step.step_id] = "failed"
                step_records.append(
                    SkillExecutionRecord(
                        step_id=step.step_id,
                        skill_name=step.skill_name,
                        operation=step.operation,
                        status="failed",
                        depends_on=list(step.depends_on),
                        latency_ms=step_latency,
                        sources=[],
                        error=f"Unexpected execution failure in skill '{step.skill_name}'.",
                    )
                )
                continue

            step_latency = round((time.perf_counter() - step_start) * 1000, 2)
            if self._guardrails is not None:
                step_guard = self._guardrails.inspect_step_result(
                    step_id=step.step_id,
                    result=result,
                )
                step_checks.extend(step_guard.checks)
                step_pii_redactions += step_guard.pii_redactions
                step_secret_findings += step_guard.secret_findings
                step_retrieval_sanitizations += step_guard.injection_neutralizations
                if step_guard.action == "block" or step_guard.sanitized_result is None:
                    statuses_by_step[step.step_id] = "blocked"
                    blocked_categories.append(step_guard.category)
                    step_records.append(
                        SkillExecutionRecord(
                            step_id=step.step_id,
                            skill_name=step.skill_name,
                            operation=step.operation,
                            status="blocked",
                            depends_on=list(step.depends_on),
                            latency_ms=step_latency,
                            sources=[],
                            error=(
                                step_guard.block_reason
                                or f"Step '{step.step_id}' blocked by retrieval guardrails."
                            )[:300],
                        )
                    )
                    continue
                result = step_guard.sanitized_result

            statuses_by_step[step.step_id] = "success"
            results_by_step[step.step_id] = result
            step_records.append(
                SkillExecutionRecord(
                    step_id=step.step_id,
                    skill_name=step.skill_name,
                    operation=step.operation,
                    status="success",
                    depends_on=list(step.depends_on),
                    latency_ms=step_latency,
                    sources=list(result.sources),
                    error=None,
                )
            )

        total_latency = round((time.perf_counter() - overall_start) * 1000, 2)
        all_sources = list(
            dict.fromkeys(
                src for rec in step_records if rec.status == "success" for src in rec.sources
            )
        )
        overall_status = self._compute_overall_status(step_records)
        trace_guardrails: GuardrailSummary | None = None
        if self._guardrails is not None:
            has_sanitization = (
                step_pii_redactions + step_secret_findings + step_retrieval_sanitizations
            ) > 0
            final_action: GuardrailAction = (
                "block"
                if overall_status == "blocked"
                else ("sanitize" if has_sanitization else "allow")
            )
            trace_guardrails = GuardrailSummary(
                final_action=final_action,
                blocked_stage="retrieval_step" if overall_status == "blocked" else None,
                blocked_category=(
                    blocked_categories[0]
                    if overall_status == "blocked" and blocked_categories
                    else None
                ),
                pii_redactions=step_pii_redactions,
                secret_findings=step_secret_findings,
                retrieval_sanitizations=step_retrieval_sanitizations,
                used_grounded_fallback=False,
                checks=step_checks,
            )

        trace = ExecutionTrace(
            trace_id=trace_id,
            request_id=context.request_id,
            intent=plan.intent,
            action=plan.action,
            selected_skills=selected_skills,
            steps=step_records,
            sources=all_sources,
            total_latency_ms=total_latency,
            overall_status=overall_status,
            guardrails=trace_guardrails,
        )

        self._logger.info(
            "Agent skill plan executed",
            extra={
                "trace_id": trace.trace_id,
                "request_id": trace.request_id,
                "intent": trace.intent.value,
                "selected_skills": trace.selected_skills,
                "overall_status": trace.overall_status,
                "step_statuses": [
                    {"step_id": s.step_id, "skill": s.skill_name, "status": s.status}
                    for s in trace.steps
                ],
                "source_count": len(trace.sources),
                "total_latency_ms": trace.total_latency_ms,
            },
        )
        return ExecutionBundle(results_by_step=results_by_step, trace=trace)

    @staticmethod
    def _find_unsatisfied_dependency(
        step: PlannedSkillStep,
        statuses_by_step: dict[str, str],
    ) -> tuple[str, str] | None:
        for dep_id in step.depends_on:
            status_val = statuses_by_step.get(dep_id, "missing")
            if status_val != "success":
                return dep_id, status_val
        return None

    @staticmethod
    def _resolve_step_arguments(
        step: PlannedSkillStep,
        results_by_step: dict[str, SkillResult],
    ) -> dict[str, Any]:
        """Resolve static arguments and generic StepInputBindings generically."""
        args = dict(step.arguments)
        for binding in step.input_bindings:
            upstream = results_by_step.get(binding.from_step_id)
            if upstream is None:
                raise SkillExecutionError(
                    f"Missing upstream result from '{binding.from_step_id}' for input binding."
                )
            if upstream.skill_name != binding.source_skill:
                raise SkillExecutionError(
                    f"Binding expected source skill '{binding.source_skill}', "
                    f"got '{upstream.skill_name}'."
                )
            if upstream.operation != binding.source_operation:
                raise SkillExecutionError(
                    f"Binding expected operation '{binding.source_operation}', "
                    f"got '{upstream.operation}'."
                )
            if binding.source_output_field not in upstream.data:
                raise SkillExecutionError(
                    f"Upstream output '{binding.source_skill}.{binding.source_operation}' "
                    f"missing field '{binding.source_output_field}'."
                )
            args[binding.target_input_field] = upstream.data[binding.source_output_field]
        return args

    @staticmethod
    def _compute_overall_status(
        records: list[SkillExecutionRecord],
    ) -> Literal[
        "success",
        "partial_success",
        "failed",
        "denied",
        "no_op",
        "unavailable",
        "blocked",
    ]:
        if not records:
            return "no_op"
        statuses = [rec.status for rec in records]
        if all(s == "success" for s in statuses):
            return "success"
        if any(s == "success" for s in statuses):
            return "partial_success"
        non_skipped = [s for s in statuses if s != "skipped"]
        if non_skipped and any(s == "blocked" for s in non_skipped):
            return "blocked"
        if non_skipped and all(s == "denied" for s in non_skipped):
            return "denied"
        return "failed"
