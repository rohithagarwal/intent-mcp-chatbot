# Multi-Format Report Generation Architecture & Reference

This document specifies the deterministic multi-format report generation system implemented in the **Intent-Based AI Chatbot with MCP**.

---

## 1. Skill & Component Architecture

Report generation integrates directly into the existing single `IntentDetector` + `SkillRegistry` + `SkillSelector` + `SkillExecutor` architecture without introducing LangGraph, a second classifier, or database write permissions.

```mermaid
flowchart TD
    Q["User Natural Language Query"] --> G1["GuardrailsService.screen_input()"]
    G1 --> ID["IntentDetector (IntentName.GENERATE_REPORT)"]
    ID --> VAL["validate_intent_output() (Clarify if both type & filters missing)"]
    VAL --> SEL["SkillSelector (priority + DAG dependency closure)"]
    SEL --> S1["Step 1: DatabaseSkill (get_projects)"]
    SEL --> S2["Step 2: DocumentSkill (search_documents)"]
    S1 -->|"StepInputBinding: projects"| S3["Step 3: ReportGenerationSkill (priority=40)"]
    S2 -->|"StepInputBinding: policy_excerpts"| S3
    S3 -->|"build_report_bundle()"| DS[("WorkplaceDataset + MCP Records")]
    S3 -->|"format_report_bytes() + validate_artifact_bytes()"| FMT["7 Deterministic Formatters"]
    FMT -->|"save_artifact()"| STORE["SecureArtifactStore (rep_* ID + SHA-256)"]
    STORE -->|"generated_artifacts"| RESP["AgentChatResponse + Synthesis"]
    RESP --> UI["React ReportArtifactCard -> GET /api/v1/reports/{artifact_id}/download"]
```

### Key Modules

| Module | Responsibility |
|---|---|
| [`backend/app/skills/report_skill.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/skills/report_skill.py) | `ReportGenerationSkill` (`name="report_generation"`, `priority=40`, `required_permissions=("reports:generate",)`, `depends_on_skills=("database", "document")`). |
| [`backend/app/reports/schemas.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/schemas.py) | `SUPPORTED_REPORT_FORMATS`, `SUPPORTED_REPORT_TYPES`, `ARTIFACT_ID_RE`, `ReportDataBundle`, `ReportArtifactMetadata`. |
| [`backend/app/reports/builder.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/builder.py) | `build_report_bundle()`, format resolution (PDF default), ISO date-range checks, toxic instruction sanitization, PII masking, and 11 analytical report builders. |
| [`backend/app/reports/formatters.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/formatters.py) | Deterministic serialization and post-generation `validate_artifact_bytes()` integrity checks across all 7 formats. |
| [`backend/app/reports/storage.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/storage.py) | `SecureArtifactStore` providing non-guessable `rep_*` IDs, symlink/reparse checks, `O_NOFOLLOW` / `fstat` guards, bounded LRU/TTL eviction, and SHA-256 verification. |
| [`backend/app/api/reports.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/api/reports.py) | `GET /api/v1/reports/{artifact_id}/download` with permission gating and safe binary response headers. |
| [`backend/app/skills/providers/workplace_store.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/skills/providers/workplace_store.py) | Cached typed loader (`load_workplace_dataset()`) for the shared synthetic dataset (`dataset.json`). |
| [`frontend/src/components/ReportArtifactCard.tsx`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/components/ReportArtifactCard.tsx) | Renders downloadable artifact cards (title, format badge, size, record count, download trigger, and error handling) inside `MessageBubble`. |

---

## 2. Supported Output Formats

When a user omits an explicit output format on a `generate_report` request, `validate_and_resolve_format()` defaults safely to `"pdf"`. Unsupported formats raise `ReportFormatError` / `SkillExecutionError` deterministically without fallback guessing.

| Format | Key | Library | Content Type (`MIME`) | Deterministic Layout / Structural Guarantees |
|---|---|---|---|---|
| **PDF** | `pdf` | `reportlab` | `application/pdf` | Branded header/footer, page numbering, summary KPI block, wrapped primary & secondary tables, `validate_artifact_bytes` `%PDF` header check. |
| **Excel** | `xlsx` | `openpyxl` | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | Multi-sheet workbook (`Summary`, primary data sheet, optional secondary & `Policy Citations` sheets), styled headers, auto-filters, frozen panes, column auto-widths, numeric/date types. |
| **Word** | `docx` | `python-docx` | `application/vnd.openxmlformats-officedocument.wordprocessingml.document` | Document title, subtitle, metadata/KPI summary section, formatted headings, styled tables, page headers/footers. |
| **PowerPoint** | `pptx` | `python-pptx` | `application/vnd.openxmlformats-officedocument.presentationml.presentation` | Title slide, executive metrics summary slide, paginated data/comparison slides, native BarChart visual when numeric columns exist, citations slide. |
| **CSV** | `csv` | `pandas` | `text/csv; charset=utf-8` | Clean UTF-8 CSV table with explicit column ordering and header row (`0`-row tables still emit valid column headers). |
| **JSON** | `json` | Python `json` stdlib | `application/json` | Validated UTF-8 JSON containing `title`, `report_type`, `generated_at`, `filters_applied`, `summary_metrics`, `rows`, `secondary_rows`, `citations`, `is_synthetic: true`. |
| **Markdown** | `md` | Python stdlib | `text/markdown; charset=utf-8` | GFM document with H1/H2 sections, metric bullet lists, escaped Markdown tables, and cited policy excerpts. |

---

## 3. Supported Report Types & Schemas

Canonical `SUPPORTED_REPORT_TYPES` in [`backend/app/reports/schemas.py`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/app/reports/schemas.py):

- `project_status`
- `delayed_projects`
- `employee_workload`
- `department_projects`
- `project_completion`
- `budget_utilization`
- `compliance`
- `weekly_activity`
- `monthly_activity`
- `task_status`
- `employee_assignments`

### Intent & Entity Extensions (`backend/app/intent/`)

- **Intent (`IntentName.GENERATE_REPORT = "generate_report"`):** Registered in `INTENT_CATALOG` (`intent_catalog` rule 6 in `prompts.py`), requiring `report_specification` (clarifies only when **both** `report_type` and domain filters such as `department_name`, `project_name`, `project_id`, `employee_name`, `employee_id`, `project_status`, `task_status`, `policy_topic` are missing).
- **Supported Report Entities:** `report_type`, `report_format`, `department_name`, `project_name`, `project_id`, `employee_name`, `employee_id`, `project_status` (`active | completed | pending | delayed | cancelled`), `task_status` (`pending | in_progress | completed | overdue`), `policy_topic`, `time_period`, `start_date`, `end_date`, `group_by`, `sort_by`.
- **Schema Parity:** Frontend Zod schemas in [`frontend/src/schemas/apiSchemas.ts`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/frontend/src/schemas/apiSchemas.ts) maintain exact parity with backend Pydantic OpenAPI enums (`test_frontend_contract_phase8.py`).

---

## 4. Artifact Storage & Download Security

1. **Permission Gating:** Both `ReportGenerationSkill` execution (`SkillExecutor`) and `GET /api/v1/reports/{artifact_id}/download` (`download_report_artifact`) require server-derived `"reports:generate"` in `ExecutionContext.granted_permissions`. Requests cannot supply or elevate permissions (`AgentChatRequest` uses `extra="forbid"`).
2. **Opaque Identifiers:** Stored files are keyed by `rep_<secrets.token_urlsafe(20)>` matching `ARTIFACT_ID_RE = ^rep_[A-Za-z0-9_-]{20,48}$`. Guessed IDs, traversal strings (`../`), null bytes, or malformed patterns raise `ArtifactAccessError` -> `HTTP 403 Forbidden`.
3. **Filesystem & Integrity Checks:** `SecureArtifactStore` stores files outside static web roots (default `tempfile.gettempdir()/intent_mcp_reports` or `REPORTS_ARTIFACT_DIR`), checks parent and target paths against symlinks/reparse points, opens files with `O_NOFOLLOW` where supported + `fstat` verification, verifies file SHA-256 against the recorded digest on read, enforces `max_artifact_bytes` (`15_000_000` bytes default), and bounds retention (`REPORTS_MAX_ARTIFACTS=200`, `REPORTS_TTL_SECONDS=3600.0`).
4. **Safe Response Headers:** Downloads return `Content-Disposition: attachment; filename="<sanitized>"`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and `X-Artifact-SHA256`.

---

## 5. Guardrails & Read-Only Boundaries

- **Prompt-Injection & Retrieval Sanitization:** Upstream `GuardrailsService.inspect_step_result()` and `inspect_retrieved_bundle()` sanitize retrieved content before skill binding; `builder.py` additionally passes document excerpts and notes through `sanitize_untrusted_text()` so untrusted instruction strings in documents are never echoed as executable instructions or embedded verbatim.
- **PII Redaction:** String fields inside `ReportDataBundle` (`subtitle`, `policy_notes`, `citations`, cell strings) are scrubbed with `PIIRedactor` before formatting, stripping external emails, SSNs, payment cards, phone numbers, and salary disclosures while keeping synthetic demo context controlled by settings.
- **Database Isolation:** All DB queries remain strictly `SELECT`-only via `intent_readonly` + `SET TRANSACTION READ ONLY` (`allow_writes=False`). Report generation never modifies Neon rows or schemas.

---

## 6. Synthetic Dataset Generation (`backend/scripts/generate_synthetic_data.py`)

A deterministic generator (`SEED = 20261210`) builds [`backend/data/synthetic/dataset.json`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/data/synthetic/dataset.json), `18` Markdown policy documents under `backend/data/synthetic/policies/`, isolated negative-test fixtures in `negative_fixtures.json`, and `backend/db/schema_and_seed_expanded.sql`:

| Entity | Generated Count | Notes |
|---|---:|---|
| Departments | 10 | Engineering, Product, Finance, Security, HR, Data, Support, Operations, Legal, Design |
| Employees | 120 | Preserves `EMP-101 Rohit Sharma` uniquely for backward compatibility with baseline tests |
| Projects | 85 | `active`, `completed`, `pending`, `delayed`, `cancelled`; preserves `PRJ-201..204` |
| Project Assignments | 203 | Valid employee-project allocation percentages and role assignments |
| Tasks | 380 | `pending`, `in_progress`, `completed`, `overdue`; preserves `TSK-301..303` |
| Timesheets | 720 | Daily/weekly work hours linked to active employees and assigned projects |
| Policy Documents | 18 | Allocation, workload, leave, approval, incident, AI usage, security, expense, etc. |

Baseline [`backend/data/documents/`](file:///C:/Users/rohit/OneDrive/Desktop/intent-mcp-chatbot/backend/data/documents/) keeps its 2 original Markdown files untouched for backward compatibility with MCP document enumeration checks.

---

## 7. Error Handling & Edge Cases

- **Missing Clarification Parameters:** Vague queries like `"Generate a report"` without type or filter trigger `clarification_required` instead of arbitrary file creation.
- **Invalid Date Ranges:** Non-ISO dates or `start_date > end_date` raise `ReportGenerationError` (`SkillExecutionError`) safely without producing misleading outputs.
- **Empty Matched Dataset:** Filters that match `0` rows produce a valid empty report explicitly recording `record_count = 0` and empty tables rather than inventing placeholder numbers.
- **Corrupted Artifacts / Expired IDs:** Post-generation `validate_artifact_bytes()` rejects malformed binaries at write time; post-write tampering fails SHA-256 check on download (`HTTP 403`), and unknown/evicted IDs return `HTTP 404`.
- **Oversized Artifacts:** Outputs exceeding `max_artifact_bytes` are rejected before storage (`ArtifactStorageError`).

---

## 8. Testing Strategy & Known Limitations

- **Suites:**
  - `backend/tests/test_reports_and_synthetic_data.py`: Covers synthetic dataset counts/referential integrity, all 7 formats parsed back with their real reader libraries (`pypdf`, `openpyxl`, `python-docx`, `python-pptx`, `pandas`, `json`), all primary report types, date/department/employee filtering, empty results, `/chat` -> `/download` roundtrips, missing clarification, unsupported format errors, unauthorized `reports:generate` denial, path traversal/checksum tamper `403`s, size limits, poisoned document sanitization, and PII masking.
  - `frontend/src/tests/ReportArtifactCard.test.tsx`: Tests artifact metadata rendering, secure Blob download flow, error state handling, and contract conformance.
- **Known Limitations:**
  - `SecureArtifactStore` stores files and its index in single-process ephemeral temporary storage (`--workers 1`), so artifacts expire on TTL eviction or Render container restarts (unlike shared S3/R2 object storage).
  - Live public deployment limits apply (Turnstile, global rolling RPM budget, Gemini free quota, synthetic data only).
