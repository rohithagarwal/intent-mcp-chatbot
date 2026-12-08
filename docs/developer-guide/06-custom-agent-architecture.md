# 06 — Custom Agent Architecture

> **Goal:** Understand how `SkillBasedAgent` (`backend/app/agent/orchestrator.py`, 917 lines) coordinates guardrails, intent classification, deterministic planning, execution, grounded synthesis, and fallback without using LangGraph or autonomous ReAct loops.

---

## 1. What Makes This a "Custom Skill-Based Agent"?

In many agent frameworks (e.g., ReAct loops or autonomous tool-calling graphs), the LLM decides at runtime: *"Should I call tool A, then loop back and call tool B, or try tool C?"* That works for open-ended coding assistants, but creates unacceptable risks for enterprise data assistants: non-deterministic routing, prompt-injected tool escalation, unbounded token/latency bills, and opaque debugging.

This project uses a **bounded, single-pass, deterministic DAG orchestrator**:
- **LLM Role 1 (`IntentDetector`):** Parse what the user wants into structured JSON (`IntentName` + `IntentEntities`).
- **Deterministic Planner (`SkillSelector` + `validate_and_order_execution_plan`):** Compute an acyclic execution plan (`ExecutionPlan`).
- **Deterministic Runner (`SkillExecutor`):** Execute approved skills topologically with deny-by-default permissions, inter-step `InputBinding`, and per-step retrieval guardrails.
- **LLM Role 2 (`SkillBasedAgent` synthesis):** Turn verified, sanitized JSON inside `<untrusted_retrieved_data>` delimiters into prose — verified by `OutputGrounder`, with automatic deterministic fallback if Gemini fails or hallucinates.

---

## 2. Core Data Models (`backend/app/agent/schemas.py`)

All models use `ConfigDict(extra="forbid")`:

| Model | Purpose | Key Fields |
|---|---|---|
| `StepInputBinding` (`L17-26`) | Declarative edge wiring upstream data into a downstream skill | `from_step_id`, `source_skill`, `source_operation`, `source_output_field`, `target_input_field` |
| `PlannedSkillStep` (`L29-39`) | One vertex in the execution plan DAG | `step_id`, `skill_name`, `operation`, `arguments`, `depends_on`, `input_bindings` |
| `ExecutionPlan` (`L42-57`) | Immutable output of `SkillSelector` | `action` (`execute`, `clarify`, `reject_unsupported`, `respond_direct`, `unavailable`, `blocked`), `intent`, `steps`, `reason` |
| `SkillExecutionRecord` (`L60-72`) | Telemetry per step in response trace | `step_id`, `skill_name`, `operation`, `status` (`success`, `failed`, `denied`, `skipped`, `blocked`), `depends_on`, `latency_ms`, `sources`, `error` |
| `ExecutionTrace` (`L75-104`) | Auditable trace attached to every response | `trace_id`, `request_id`, `intent`, `action`, `selected_skills`, `steps`, `sources`, `total_latency_ms`, `overall_status`, `guardrails` |
| `ExecutionBundle` (`L107-113`) | Executor return value | `results_by_step: dict[str, SkillResult]`, `trace: ExecutionTrace` |
| `AgentResult` (`L116-138`) | Complete structured output returned by API | `answer`, `status` (8 values), `intent_result`, `selected_skills`, `clarification_question`, `sources`, `execution_trace`, `used_synthesis_fallback`, `usage` |

---

## 3. Shared Guardrails Invariant (`SkillBasedAgent.__init__`, `L42-L75`)

Look closely at [`orchestrator.py:L55-L75`](../../backend/app/agent/orchestrator.py#L55-L75):
- In `production` (`settings.app_env == "production"`), `guardrails` **cannot** be `None` (fail-closed `GuardrailConfigurationError`).
- If a caller passes a custom `SkillExecutor`, the constructor asserts **`executor.guardrails is guardrails`** (exact object identity)! Why? So the input screener, per-step sanitizer, bundle sanitizer, and output grounder always share the exact same ephemeral HMAC secret fingerprints and PII policy.

---

## 4. Orchestration Pseudocode (`handle_query` & `_execute_after_intent`)

```python
# Conceptual trace of SkillBasedAgent.handle_query() (orchestrator.py:L82-L567)
async def handle_query(query, context):
    # Stage A: Pre-Intent Input Guardrails
    if guardrails:
        in_dec = await guardrails.screen_input(query, context)
        if in_dec.action == "block":
            return AgentResult(
                status="blocked",
                intent_result=guardrails.build_blocked_input_intent_result(),  # "[BLOCKED_BY_GUARDRAILS]"
                sources=[],
                execution_trace=ExecutionTrace(overall_status="blocked", guardrails=...),
            )
        effective_query = in_dec.sanitized_query
    else:
        effective_query = query

    # Stage B: Intent Classification (zero DB/skill permissions)
    intent_exec = await intent_service.detect_intent(effective_query)

    # Stage C: Sanitize Entities + Snapshot Registry + Build ExecutionPlan
    entities = guardrails.sanitize_intent_entities(intent_exec.result.entities)
    snapshot = registry.snapshot()  # immutable for this entire request
    plan = selector.select(intent_result, snapshot=snapshot)

    # Stage D: Non-execute Fast Paths
    if plan.action == "reject_unsupported":
        return finalize_direct_message(status="unsupported", ...)
    if plan.action == "unavailable":
        return finalize_direct_message(status="unavailable", sanitized_reason=...)
    if plan.action == "clarify":
        return finalize_direct_message(status="clarification_required", ...)
    if plan.action == "respond_direct":
        answer = await _synthesize_general_conversation(intent_result)
        validate_output(answer, require_grounded=False)
        return AgentResult(status="completed", ...)

    # Stage E: Execute Skill DAG
    bundle = await executor.execute(plan, context, snapshot=snapshot)
    if bundle.trace.overall_status == "blocked":
        return blocked_result(stage="retrieval_step", sources=[])
    if bundle.trace.overall_status == "denied":
        return AgentResult(status="denied", answer=_build_denied_message(...), ...)
    if bundle.trace.overall_status == "failed" or not bundle.results_by_step:
        return AgentResult(status="failed", answer=_build_failed_message(...), ...)

    # Stage F: Combined Bundle Guardrails (<= 24,000 chars + cross-record secret scan)
    bundle_guard = guardrails.inspect_retrieved_bundle(bundle)
    if bundle_guard.action == "block":
        return blocked_result(stage="retrieval_bundle", sources=[])

    # Stage G: Grounded Synthesis -> OutputGrounder -> Deterministic Fallback if Needed
    draft_answer, used_fallback, usage = await _synthesize_from_results(intent_result, active_bundle)
    out_dec = guardrails.validate_output(answer=draft_answer, bundle=active_bundle, require_grounded=True)
    if out_dec.action == "fallback":
        fallback = _build_deterministic_fallback(active_bundle)
        sanitize_final_output(fallback, stage="fallback")
        used_fallback = True
    elif out_dec.action == "block":
        return blocked_result(stage="output", sources=[])

    return AgentResult(
        status="partial" if active_bundle.trace.overall_status == "partial_success" else "completed",
        answer=final_answer,
        ...
    )
```

---

## 5. How the 8 Response Statuses Map cleanly to Execution Outcomes

| `AgentResult.status` | When Returned |
|---|---|
| `"completed"` | Conversational direct reply OR all executed DAG steps succeeded (even if grounded synthesis fell back deterministically) |
| `"partial"` | Multi-skill DAG produced >=1 `"success"` step, while >=1 other step was `"failed"`, `"denied"`, or `"skipped"` |
| `"clarification_required"` | Missing `MissingParameterGroup`, `AMBIGUOUS`, or unresolved pronoun reference |
| `"unsupported"` | Out-of-scope query (`UNSUPPORTED` or `is_supported=False`) |
| `"unavailable"` | Matching skill(s) disabled (e.g., `APISkill` when `MCP_API_ENABLED=false`) or plan build failed |
| `"denied"` | All root steps blocked by server-side `ExecutionContext` permission check |
| `"failed"` | Plan ran, zero steps succeeded (`bundle.results_by_step` is empty) |
| `"blocked"` | Blocked at `"input"`, `"retrieval_step"`, `"retrieval_bundle"`, or `"output"` guardrail stage |

---

## 6. Agent Orchestration vs. MCP Communication

A crucial architectural distinction:
- **`SkillBasedAgent` + `SkillExecutor` = Orchestration.** They know about intents, multi-step DAGs, `BusinessSkill` depending on `DatabaseSkill` + `DocumentSkill`, clarification UX, and grounded prose synthesis. They **never speak JSON-RPC** and never open DB pools or pipes.
- **`MCPClientManager` + `_MCPServerActor` = Communication Transport.** Triggered strictly from inside `MCP*DataProvider` when a skill runs `skill.execute()`. They know nothing about `IntentName` or answer synthesis; they only enforce `MCPToolAllowlist`, JSON schema arguments, and stdio pipe transport to child processes.

**Next:** [07 — Skill Registry and Selection](07-skill-registry-and-selection.md)
