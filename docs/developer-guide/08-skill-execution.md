# 08 — Skill Execution

> **Goal:** Trace how `plan_validator.py` and `SkillExecutor` safely execute a multi-skill DAG, enforce permissions per step, bind `ContextVar`, inspect intermediate outputs, and run concrete skills.

---

## 1. Multi-Skill Execution Diagram (`compare_projects_with_policy`)

```mermaid
flowchart TD
    Plan["ExecutionPlan (steps: step_1, step_2, step_3)"] --> Val["validate_and_order_execution_plan() (Kahn's Sort + Cycle Check)"]
    Val --> Loop["For step in ordered_steps"]

    Loop --> Dep{"All depends_on steps == 'success'?"}
    Dep -->|"No"| Skip["Record status = 'skipped'"]
    Dep -->|"Yes"| Perm{"skill.required_permissions <= context.granted_permissions?"}
    Perm -->|"No"| Deny["Record status = 'denied' (Zero execution)"]
    Perm -->|"Yes"| Resolve["Resolve StepInputBinding from results_by_step"]

    Resolve --> ValidateIO["Validate Input Schema -> Bind ContextVar -> await skill.execute() -> Validate Output Schema"]
    ValidateIO -->|"SkillExecutionError / ValidationError"| Fail["Record status = 'failed'"]
    ValidateIO -->|"MCPBackpressureError"| Raise503["Propagate -> HTTP 503 Retry-After: 2"]
    ValidateIO -->|"SkillResult"| Guard["guardrails.inspect_step_result(step_id, result)"]

    Guard -->|"action == 'block'"| Blk["Record status = 'blocked' (Do NOT store result)"]
    Guard -->|"Sanitized SkillResult"| Store["Store sanitized_result in results_by_step[step_id], status = 'success'"]
```

---

## 2. DAG Validation & Topological Ordering (`backend/app/agent/plan_validator.py`)

Before executing a single step, `validate_and_order_execution_plan(plan, registry)` (`L9-L84`) proves the plan is safe and unambiguous:
1. Rejects duplicate `step_id` values (`L22-L24`).
2. Rejects any unknown or disabled skill (`L26-L31`).
3. Rejects self-dependencies (`dep_id == step.step_id`) and missing dependency IDs (`L41-L49`).
4. Verifies every `StepInputBinding.from_step_id` also appears inside that step's `depends_on` list (`L52-L58`) so data never flows along an undeclared edge.
5. Runs **Kahn's topological sort** (`L60-L84`) breaking ties by `original_index` so step execution order is 100% deterministic, raising `PlanValidationError` if any cycle prevents all steps from finishing.

---

## 3. Step-by-Step Execution Mechanics (`backend/app/agent/executor.py`)

Inside `SkillExecutor.execute(plan, context, snapshot)` (`L59-L343`):

1. **Upstream Failure Propagation (`_find_unsatisfied_dependency`, `L346-L354`):** If `step_1` or `step_2` ended as `"failed"`, `"denied"`, `"skipped"`, or `"blocked"`, downstream `step_3` (`BusinessSkill`) is marked `"skipped"` with reason `Skipped because dependency 'step_X' has status '...'` — it is **never** executed with missing upstream inputs.
2. **Deny-by-Default Permission Gate (`L153-L177`):** Computes `missing = set(skill.required_permissions) - set(context.granted_permissions)`. Remember even if `BusinessSkill` succeeded earlier in an imaginary DAG, *each step* independently validates its own permissions (`db:read`, `documents:read`, `api:read`, `business:execute`).
3. **`StepInputBinding` Resolution (`_resolve_step_arguments`, `L357-L385`):** Reads `upstream = results_by_step[binding.from_step_id]`, verifies `source_skill` & `source_operation` match, extracts `upstream.data[binding.source_output_field]`, and injects it into `resolved_args[binding.target_input_field]`.
4. **Task-Local `ExecutionContext` Binding (`skills/context.py`, `L185-L189`):**
   ```python
   token = set_execution_context(context)
   try:
       result = await skill.execute(validated_input, context)
   finally:
       reset_execution_context(token)
   ```
   **Why `ContextVar`?** Because `MCP*DataProvider` classes conform to clean abstract provider protocols (`get_projects(...)`) without cluttering every domain method signature with security contexts — yet `_BaseMCPDataProvider._invoke_tool()` (`skills/providers/mcp.py:L19-L44`) calls `get_execution_context()` inside the async task and refuses to call `MCPClientManager` if `None`! Even under concurrent asyncio requests, `contextvars.ContextVar` stays strictly isolated per coroutine task.
5. **Pre-Binding Retrieval Guardrails (`L237-L265`):** Immediately after `skill.execute()` returns valid Pydantic output, `executor` passes `result` through `guardrails.inspect_step_result()`. Therefore **even downstream `BusinessSkill` only sees sanitized, secret-checked, PII-redacted data!**

---

## 4. The 4 Concrete Skills (`backend/app/skills/`)

| Skill Class | File | Permissions | Provider Protocol | Key Logic |
|---|---|---|---|---|
| `DatabaseSkill` (`priority=100`) | [`database_skill.py`](../../backend/app/skills/database_skill.py) | `("db:read",)` | `DatabaseDataProvider` | Supports `get_employee_details`, `get_projects`, `get_tasks`, `get_department_info`, and `compare_projects_with_policy` (`get_projects`). Validates rows into `EmployeeRecord`, `ProjectRecord`, `TaskRecord`, `DepartmentRecord`. |
| `DocumentSkill` (`priority=100`) | [`document_skill.py`](../../backend/app/skills/document_skill.py) | `("documents:read",)` | `DocumentDataProvider` | Supports `search_documents` & `compare_projects_with_policy`. Calls `semantic_search_documents` when callable (`top_k`/`include_synthetic`), falling back cleanly via `inspect.signature` matching; validates `DocumentExcerptRecord`; preserves canonical `source_citation` (`[CHK-...]`). |
| `APISkill` (`priority=100`) | [`api_skill.py`](../../backend/app/skills/api_skill.py) | `("api:read",)` | `APIDataProvider` | Supports `get_customer_activity`. Validates `CustomerProfileRecord` + `CustomerActivityRecord`. Disabled when `MCP_API_ENABLED=false` or `SKILLS_DISABLED=["api"]`. |
| `BusinessSkill` (`priority=50`) | [`business_skill.py`](../../backend/app/skills/business_skill.py) | `("business:execute",)` | *(Pure computation — zero I/O)* | Consumes bound `projects` + `policy_excerpts`. `_evaluate_projects_against_policy()` checks `"at most 2 concurrent active or pending"` and `"no more than 1 pending project"` rules across retrieved rows, emitting `AllocationFinding` records (`compliant` / `non_compliant` / `attention_needed` / `informational`). |

---

## 5. Provider Abstraction (`backend/app/skills/providers/`)

- **`protocols.py` (`L1-76`):** `@runtime_checkable` Protocols (`DatabaseDataProvider`, `APIDataProvider`, `DocumentDataProvider`). Skills import *only* protocols.
- **`synthetic.py` (`L1-357`):** In-memory static synthetic provider implementations (`SyntheticDatabaseDataProvider`, `SyntheticAPIDataProvider`, `SyntheticDocumentDataProvider`) used in offline unit tests and when `MCP_ENABLED=false` in dev.
- **`mcp.py` (`L1-203`):** Production providers (`MCPDatabaseDataProvider`, `MCPAPIDataProvider`, `MCPDocumentDataProvider`) wrapping `MCPClientManager.call_tool(...)`, re-raising `MCPBackpressureError` (`503`) cleanly while converting other `MCPError` subclasses into `SkillExecutionError` (`status="failed"`).

**Next:** [09 — MCP Architecture](09-mcp-architecture.md)
