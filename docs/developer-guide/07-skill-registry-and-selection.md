# 07 — Skill Registry and Selection

> **Goal:** Learn how capabilities ("Skills") declare strict Pydantic contracts, how `SkillRegistry` validates DAG consistency at startup, and how `SkillSelector` builds an execution plan with zero LLM involvement.

---

## 1. Skill Selection DAG Diagram

```mermaid
flowchart TD
    In["IntentDetectionResult"] --> G1{"is_supported == False?"}
    G1 -->|"Yes"| ActUnsup["action = reject_unsupported"]
    G1 -->|"No"| G2{"requires_clarification or AMBIGUOUS?"}
    G2 -->|"Yes"| ActClar["action = clarify"]
    G2 -->|"No"| G3{"GENERAL_CONVERSATION?"}
    G3 -->|"Yes"| ActDirect["action = respond_direct"]
    G3 -->|"No"| Find["snapshot.find_by_intent(intent, enabled_only=True)"]

    Find -->|"Empty"| ActUnavail["action = unavailable"]
    Find -->|"Sorted by (priority, name)"| Pick["Pick winner = candidates[0]"]
    Pick -->|"compare_projects_with_policy -> business (priority=50)"| DFS["Post-order DFS over depends_on_skills"]

    DFS --> S1["step_1: database (get_projects)"]
    DFS --> S2["step_2: document (search_documents)"]
    S1 -->|"InputBinding: projects -> projects"| S3["step_3: business (compare_projects_with_policy)"]
    S2 -->|"InputBinding: excerpts -> policy_excerpts"| S3
    S3 --> Topo["validate_and_order_execution_plan() (Kahn's Topological Sort)"]
    Topo --> Plan["ExecutionPlan(action='execute')"]
```

---

## 2. What Is a Skill? (`backend/app/skills/base.py` & `schemas.py`)

Every skill subclasses `BaseSkill(ABC)` (`base.py:L36-L124`) and defines:
- `name`: Unique lowercase identifier (`^[a-z][a-z0-9_-]{1,63}$`), e.g., `"database"`, `"document"`, `"api"`, `"business"`.
- `priority`: Selection precedence (lower wins! `BusinessSkill.priority = 50`, others default to `100` so `BusinessSkill` automatically wins composite intents without modifying selector code).
- `required_permissions`: Server-side permission tokens (`("db:read",)`, `("documents:read",)`, `("api:read",)`, `("business:execute",)`). Wildcards like `"*"` are forbidden.
- `supported_intents` & `operations`: Maps each supported `IntentName` to a frozen `SkillOperationSpec` (`schemas.py:L43-L66`):
  - `operation`: Concrete operation string (`"get_projects"`, `"search_documents"`, etc.)
  - `entity_arg_map`: Maps `IntentEntities` field names -> skill input field names
  - `query_fallback_arg`: Optional fallback arg fed `normalized_query` when still `None` (e.g., `DocumentSkill` maps `search_query`!)
  - `depends_on_skills`: Tuple of upstream skill names required first
  - `input_bindings`: `InputBinding` objects wiring `(source_skill, source_operation, source_output_field) -> target_input_field`
  - `input_schema` / `output_schema`: Optional operation-specific Pydantic models (falling back to skill-level `BaseSkill.input_schema`/`output_schema`).

---

## 3. Startup Contract Validation (`backend/app/skills/registry.py`)

`SkillRegistry` (`L439-L691`) prevents broken skill plugins from silently failing at runtime:

### On `register(skill)` (`L446-L452`) via `_validate_skill_contract()` (`L185-L291`):
1. Verifies `BaseSkill` inheritance, valid lowercase name, non-empty description.
2. Requires `required_permissions` to be non-empty and free of wildcards (`*`).
3. Rejects registering system intents (`AMBIGUOUS`, `UNSUPPORTED`, `GENERAL_CONVERSATION`).
4. Verifies `operations.keys() == set(supported_intents)`.
5. Checks that every `entity_arg_map` source is a valid `IntentEntities` field and every target + `query_fallback_arg` + `input_binding.target_input_field` exists on the operation's `input_schema`.
6. Verifies every **required** field on `input_schema` can actually be populated by `operation`, `entity_arg_map`, `query_fallback_arg`, or an `input_binding`!

### On `validate_all()` (`L563-L662`):
1. `_validate_operation_dependencies()` (`L572-L620`): Confirms every referenced dependency skill is registered, supports the same `IntentName`, and exposes the exact `source_operation` and `source_output_field`.
2. `_validate_binding_compatibility()` (`L160-L182`): Strictly checks Python/Pydantic field type compatibility across edges! Notably (`_is_single_type_compatible`, `L91-L145`):
   - `bool` is NOT accepted as compatible with `int` or `float`
   - Nullable upstream outputs (`T | None`) cannot feed non-nullable required downstream inputs without conversion
   - Unrelated `BaseModel` classes cannot duck-type match; variadic `tuple[T, ...]` is explicitly rejected cleanly.
3. `_detect_dependency_cycles()` (`L622-L662`): Runs 3-color DFS across each intent's dependency graph and raises `SkillDependencyError` on any cycle.

### Deep Immutability Per Request (`snapshot()`, `L375-L436`)
At the start of each request, `SkillBasedAgent` captures `snapshot = registry.snapshot()`. `SkillRegistrySnapshot` stores frozen `MappingProxyType` mappings wrapping `ReadOnlySkillView` (`__slots__`-locked proxies). Even if an admin dynamically toggled `disable()` mid-request in Python, active requests see a consistent point-in-time snapshot.

---

## 4. `SkillSelector` (`backend/app/agent/selector.py`)

`SkillSelector.select(intent_result, snapshot)` (`L28-L100`) performs purely deterministic planning:

1. **Pre-selection short-circuits:** Checks `UNSUPPORTED` -> `reject_unsupported`, `requires_clarification`/`AMBIGUOUS` -> `clarify`, `GENERAL_CONVERSATION` -> `respond_direct`.
2. **Candidate selection:** Calls `snapshot.find_by_intent(intent_result.intent, enabled_only=True)` (sorted ascending by `(skill.priority, skill.name)`). Takes `primary_skill = candidates[0]`.
   - If empty (e.g., `APISkill` disabled when `MCP_API_ENABLED=false`), returns `action="unavailable"` cleanly.
3. **Post-order DFS Dependency Expansion (`_build_plan_steps`, `L102-L180`):**
   - For `compare_projects_with_policy`, visits `"business"` -> visits `"database"` (`step_1`) -> visits `"document"` (`step_2`) -> emits `"business"` (`step_3`) with `depends_on=["step_1", "step_2"]` and concrete `StepInputBinding` objects referencing exact `"step_1"` / `"step_2"` IDs!
   - If any required dependency is disabled in `snapshot` (for instance, `document` disabled while `business` is enabled), `_build_plan_steps` raises `PlanValidationError`, which `select()` catches and maps to `action="unavailable"`.
4. **Argument Binding (`_build_arguments`, `L182-L192`):** Populates `{"operation": spec.operation}` + mapped non-None entities + `query_fallback_arg` if `None`.
5. **Final Plan Verification:** Passes the built `ExecutionPlan` through `validate_and_order_execution_plan()` before returning.

---

## 5. Skill Selection vs. Skill Execution

| Dimension | Skill Selection (`SkillSelector`) | Skill Execution (`SkillExecutor`) |
|---|---|---|
| **When it runs** | Before any permissions or I/O | After `ExecutionPlan` is validated |
| **Inputs** | `IntentDetectionResult`, `SkillRegistrySnapshot` | `ExecutionPlan`, `ExecutionContext` (permissions), `SkillRegistrySnapshot` |
| **Side effects** | Pure in-memory planning (`0` I/O, `0` MCP calls) | Binds `ContextVar`, runs skills -> MCP calls -> per-step guardrails |
| **Failure modes** | Returns `unavailable`, `clarify`, `reject_unsupported` | Marks step `denied`, `failed`, `skipped`, or `blocked` inside `ExecutionTrace` |

**Next:** [08 — Skill Execution](08-skill-execution.md)
