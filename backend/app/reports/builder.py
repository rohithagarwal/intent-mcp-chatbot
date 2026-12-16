"""Deterministic enterprise report data builder across all Phase 8 report types."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.guardrails.patterns import sanitize_untrusted_text
from app.guardrails.pii import PIIRedactor
from app.reports.schemas import (
    SUPPORTED_REPORT_FORMATS,
    SUPPORTED_REPORT_TYPES,
    ReportDataBundle,
    ReportFormat,
)
from app.skills.providers.workplace_store import WorkplaceDataset, load_workplace_dataset
from app.skills.schemas import DocumentExcerptRecord, ProjectRecord


class ReportGenerationError(ValueError):
    """Raised when report parameters, date bounds, or data inputs are invalid."""


_TYPE_ALIASES: dict[str, str] = {
    "project": "project_status",
    "projects": "project_status",
    "project_summary": "project_status",
    "status": "project_status",
    "delayed": "delayed_projects",
    "overdue_projects": "delayed_projects",
    "workload": "employee_workload",
    "workloads": "employee_workload",
    "employee_workloads": "employee_workload",
    "department": "department_projects",
    "department_summary": "department_projects",
    "completion": "project_completion",
    "completion_summary": "project_completion",
    "budget": "budget_utilization",
    "budgets": "budget_utilization",
    "allocation_compliance": "compliance",
    "policy_compliance": "compliance",
    "project_allocation_compliance": "compliance",
    "weekly": "weekly_activity",
    "weekly_summary": "weekly_activity",
    "monthly": "monthly_activity",
    "monthly_summary": "monthly_activity",
    "timesheet": "weekly_activity",
    "timesheets": "weekly_activity",
    "timesheet_summary": "weekly_activity",
    "daily_timesheet": "weekly_activity",
    "weekly_timesheet": "weekly_activity",
    "monthly_timesheet": "monthly_activity",
    "pending_timesheets": "weekly_activity",
    "pending_timesheet_approvals": "weekly_activity",
    "billable_hours": "monthly_activity",
    "utilization": "monthly_activity",
    "overtime": "weekly_activity",
    "tasks": "task_status",
    "pending_tasks": "task_status",
    "task_productivity": "task_status",
    "assignments": "employee_assignments",
    "project_assignments": "employee_assignments",
}


def validate_and_resolve_format(raw_format: str | None) -> ReportFormat:
    """Default omitted format to 'pdf' and strictly reject unsupported extensions."""
    if raw_format is None or not raw_format.strip():
        return "pdf"
    cleaned = raw_format.strip().lower().lstrip(".")
    alias_map = {
        "excel": "xlsx",
        "spreadsheet": "xlsx",
        "word": "docx",
        "doc": "docx",
        "powerpoint": "pptx",
        "ppt": "pptx",
        "presentation": "pptx",
        "markdown": "md",
    }
    resolved = alias_map.get(cleaned, cleaned)
    if resolved not in SUPPORTED_REPORT_FORMATS:
        raise ReportGenerationError(
            f"Unsupported report format '{raw_format}'. Supported formats: {', '.join(SUPPORTED_REPORT_FORMATS)}."
        )
    return resolved  # type: ignore[return-value]


def parse_and_validate_date_range(
    *,
    start_date: str | None,
    end_date: str | None,
    time_period: str | None,
    reference_date: date,
) -> tuple[date | None, date | None]:
    """Validate ISO dates and time_period windows cleanly without silent guesses."""
    s_dt: date | None = None
    e_dt: date | None = None

    if start_date:
        try:
            s_dt = date.fromisoformat(start_date.strip())
        except ValueError as exc:
            raise ReportGenerationError(
                f"Invalid start_date '{start_date}'. Expected ISO format YYYY-MM-DD."
            ) from exc
    if end_date:
        try:
            e_dt = date.fromisoformat(end_date.strip())
        except ValueError as exc:
            raise ReportGenerationError(
                f"Invalid end_date '{end_date}'. Expected ISO format YYYY-MM-DD."
            ) from exc

    if s_dt and e_dt and s_dt > e_dt:
        raise ReportGenerationError(
            f"Invalid date range: start_date ({s_dt.isoformat()}) cannot be after end_date ({e_dt.isoformat()})."
        )

    if not s_dt and not e_dt and time_period:
        low_tp = time_period.strip().lower()
        if "week" in low_tp or "7d" in low_tp or "7_day" in low_tp:
            e_dt = reference_date
            s_dt = reference_date - timedelta(days=7)
        elif "month" in low_tp or "30d" in low_tp or "30_day" in low_tp:
            e_dt = reference_date
            s_dt = reference_date - timedelta(days=30)
        elif "quarter" in low_tp or "90d" in low_tp:
            e_dt = reference_date
            s_dt = reference_date - timedelta(days=90)

    return s_dt, e_dt


def resolve_report_type(
    *,
    raw_report_type: str | None,
    department_name: str | None,
    employee_name: str | None,
    employee_id: str | None,
    project_status: str | None,
    task_status: str | None,
    policy_topic: str | None,
    time_period: str | None,
) -> str:
    """Resolve canonical report_type deterministically from user query entities."""
    if raw_report_type and raw_report_type.strip():
        key = raw_report_type.strip().lower().replace("-", "_").replace(" ", "_")
        mapped = _TYPE_ALIASES.get(key, key)
        if mapped in SUPPORTED_REPORT_TYPES:
            return mapped
        raise ReportGenerationError(
            f"Unsupported report_type '{raw_report_type}'. Supported types: {', '.join(SUPPORTED_REPORT_TYPES)}."
        )

    if project_status == "delayed":
        return "delayed_projects"
    if task_status is not None:
        return "task_status"
    if policy_topic is not None:
        return "compliance"
    if time_period:
        low = time_period.lower()
        if "week" in low:
            return "weekly_activity"
        if "month" in low:
            return "monthly_activity"
    if department_name is not None:
        return "department_projects"
    if employee_name is not None or employee_id is not None:
        return "employee_assignments"
    return "project_status"


def _sanitize_value(value: Any, pii_redactor: PIIRedactor | None) -> Any:
    if isinstance(value, str):
        cleaned, _ = sanitize_untrusted_text(value)
        if pii_redactor is not None:
            cleaned = pii_redactor.redact_text(cleaned, is_synthetic_context=True).redacted_text
        return cleaned
    return value


def _sanitize_rows(rows: list[dict[str, Any]], pii_redactor: PIIRedactor | None) -> list[dict[str, Any]]:
    return [{k: _sanitize_value(v, pii_redactor) for k, v in row.items()} for row in rows]


def _in_date_window(iso_str: str | None, s_dt: date | None, e_dt: date | None) -> bool:
    if not s_dt and not e_dt:
        return True
    if not iso_str:
        return False
    try:
        dt = date.fromisoformat(iso_str[:10])
    except ValueError:
        return False
    if s_dt and dt < s_dt:
        return False
    if e_dt and dt > e_dt:
        return False
    return True


def _edit_distance_at_most_one(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) <= 1
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] != longer[j]:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
        else:
            i += 1
            j += 1
    return True


def _matches_employee_name(query: str | None, candidate: str | None) -> bool:
    if not query:
        return True
    cand = str(candidate or "").strip().lower()
    if not cand:
        return False
    q = query.strip().lower()
    if q in cand:
        return True
    q_tokens = [t for t in q.replace(".", " ").split() if t]
    c_tokens = [t for t in cand.replace(".", " ").split() if t]
    if not q_tokens or not c_tokens:
        return False
    return all(
        any(
            qt in ct or (len(qt) >= 4 and _edit_distance_at_most_one(qt, ct))
            for ct in c_tokens
        )
        for qt in q_tokens
    )


def _apply_sort(rows: list[dict[str, Any]], sort_by: str | None, default_key: str) -> list[dict[str, Any]]:
    key = sort_by.strip().lower().replace(" ", "_") if sort_by else default_key
    if not rows or key not in rows[0]:
        return rows
    return sorted(rows, key=lambda r: (r.get(key) is None, str(r.get(key))))


def _dataset_or_upstream(
    dataset: WorkplaceDataset | None,
    upstream_projects: list[ProjectRecord],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], date]:
    if dataset is not None:
        ref = date.fromisoformat(dataset.metadata.get("generated_reference_date", "2026-12-10"))
        # Merge any explicit upstream records not present in store cleanly
        proj_by_id = {p["project_id"]: dict(p) for p in dataset.projects}
        for up in upstream_projects:
            if up.project_id not in proj_by_id:
                proj_by_id[up.project_id] = up.model_dump()
        return (
            list(proj_by_id.values()),
            [dict(e) for e in dataset.employees],
            [dict(t) for t in dataset.tasks],
            [dict(d) for d in dataset.departments],
            [dict(a) for a in dataset.project_assignments],
            [dict(ts) for ts in dataset.timesheets],
            ref,
        )

    projs = [p.model_dump() for p in upstream_projects]
    return projs, [], [], [], [], [], date(2026, 12, 10)


def build_report_bundle(
    *,
    report_type: str | None = None,
    department_name: str | None = None,
    employee_name: str | None = None,
    employee_id: str | None = None,
    project_name: str | None = None,
    project_id: str | None = None,
    project_status: str | None = None,
    task_status: str | None = None,
    policy_topic: str | None = None,
    time_period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    group_by: str | None = None,
    sort_by: str | None = None,
    upstream_projects: list[ProjectRecord] | None = None,
    upstream_excerpts: list[DocumentExcerptRecord] | None = None,
    dataset: WorkplaceDataset | None = None,
    pii_redactor: PIIRedactor | None = None,
) -> ReportDataBundle:
    """Build a verified, deterministically structured ReportDataBundle from dataset + MCP context."""
    active_ds = dataset if dataset is not None else load_workplace_dataset()
    up_projs = upstream_projects or []
    up_docs = upstream_excerpts or []

    projects, employees, tasks, departments, assignments, timesheets, ref_date = _dataset_or_upstream(
        active_ds, up_projs
    )

    resolved_type = resolve_report_type(
        raw_report_type=report_type,
        department_name=department_name,
        employee_name=employee_name,
        employee_id=employee_id,
        project_status=project_status,
        task_status=task_status,
        policy_topic=policy_topic,
        time_period=time_period,
    )
    raw_type_key = report_type.strip().lower().replace("-", "_").replace(" ", "_") if report_type else ""
    explicit_period_type = raw_type_key in {
        "weekly_activity",
        "weekly",
        "weekly_summary",
        "weekly_timesheet",
        "monthly_activity",
        "monthly",
        "monthly_summary",
        "monthly_timesheet",
    }
    if resolved_type in {"weekly_activity", "monthly_activity"} and explicit_period_type and not time_period and not start_date and not end_date:
        time_period = "weekly" if resolved_type == "weekly_activity" else "monthly"

    s_dt, e_dt = parse_and_validate_date_range(
        start_date=start_date,
        end_date=end_date,
        time_period=time_period,
        reference_date=ref_date,
    )

    dept_q = department_name.strip().lower() if department_name else None
    emp_name_q = employee_name.strip().lower() if employee_name else None
    emp_id_q = employee_id.strip().lower() if employee_id else None
    proj_name_q = project_name.strip().lower() if project_name else None
    proj_id_q = project_id.strip().lower() if project_id else None
    pstatus_q = project_status.strip().lower() if project_status else None
    tstatus_q = task_status.strip().lower() if task_status else None

    filters_applied = {
        k: v
        for k, v in {
            "department_name": department_name,
            "employee_name": employee_name,
            "employee_id": employee_id,
            "project_name": project_name,
            "project_id": project_id,
            "project_status": project_status,
            "task_status": task_status,
            "start_date": s_dt.isoformat() if s_dt else None,
            "end_date": e_dt.isoformat() if e_dt else None,
            "group_by": group_by,
            "sort_by": sort_by,
        }.items()
        if v is not None
    }

    def _match_proj(p: dict[str, Any]) -> bool:
        if dept_q and dept_q not in str(p.get("department", "")).lower():
            return False
        if emp_id_q and str(p.get("owner_employee_id", "")).lower() != emp_id_q:
            return False
        if emp_name_q and not _matches_employee_name(emp_name_q, p.get("owner_employee")):
            return False
        if proj_id_q and str(p.get("project_id", "")).lower() != proj_id_q:
            return False
        if proj_name_q and proj_name_q not in str(p.get("project_name", "")).lower():
            return False
        if pstatus_q and pstatus_q != "all" and str(p.get("status", "")).lower() != pstatus_q:
            return False
        return _in_date_window(p.get("deadline"), s_dt, e_dt) if (s_dt or e_dt) else True

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    citations: list[str] = ["synthetic_demo_database:workplace_dataset"]
    for ex in up_docs:
        if ex.source_citation and ex.source_citation not in citations:
            citations.append(ex.source_citation)
    policy_notes: list[str] = [ex.excerpt[:240] for ex in up_docs[:3]]

    secondary_title: str | None = None
    secondary_cols: list[str] = []
    secondary_rows: list[dict[str, Any]] = []

    if resolved_type in {"project_status", "department_projects"}:
        filtered = [p for p in projects if _match_proj(p)]
        cols = ["project_id", "project_name", "department", "owner_employee", "status", "priority", "completion_pct", "deadline"]
        rows = _apply_sort(
            [{c: p.get(c) for c in cols} for p in filtered],
            sort_by,
            "project_id",
        )
        dept_counts: dict[str, int] = {}
        for p in filtered:
            d = str(p.get("department", "Unknown"))
            dept_counts[d] = dept_counts.get(d, 0) + 1
        secondary_title = "Projects by Department"
        secondary_cols = ["department", "project_count"]
        secondary_rows = [{"department": k, "project_count": v} for k, v in sorted(dept_counts.items())]
        summary = {
            "total_projects": len(filtered),
            "active_projects": sum(1 for p in filtered if p.get("status") == "active"),
            "pending_projects": sum(1 for p in filtered if p.get("status") == "pending"),
            "delayed_projects": sum(1 for p in filtered if p.get("status") == "delayed" or p.get("is_delayed")),
            "completed_projects": sum(1 for p in filtered if p.get("status") == "completed"),
            "average_completion_pct": round(
                sum(float(p.get("completion_pct", 0)) for p in filtered) / len(filtered), 1
            ) if filtered else 0.0,
        }
        title = f"{department_name} Department Project Report" if department_name else "Enterprise Project Status Report"

    elif resolved_type == "delayed_projects":
        filtered = [
            p for p in projects
            if _match_proj(p) and (p.get("status") == "delayed" or bool(p.get("is_delayed")))
        ]
        cols = ["project_id", "project_name", "department", "owner_employee", "priority", "completion_pct", "deadline", "budget_usd", "spent_usd"]
        rows = _apply_sort([{c: p.get(c) for c in cols} for p in filtered], sort_by, "deadline")
        dept_counts = {}
        for p in filtered:
            d = str(p.get("department", "Unknown"))
            dept_counts[d] = dept_counts.get(d, 0) + 1
        secondary_title = "Delayed Projects by Department"
        secondary_cols = ["department", "delayed_count"]
        secondary_rows = [{"department": k, "delayed_count": v} for k, v in sorted(dept_counts.items())]
        summary = {
            "delayed_projects_count": len(filtered),
            "total_delayed_budget_usd": round(sum(float(p.get("budget_usd", 0.0)) for p in filtered), 2),
            "total_delayed_spent_usd": round(sum(float(p.get("spent_usd", 0.0)) for p in filtered), 2),
            "average_completion_pct": round(sum(float(p.get("completion_pct", 0)) for p in filtered) / len(filtered), 1) if filtered else 0.0,
        }
        title = "Delayed Projects Risk & Recovery Report"

    elif resolved_type in {"employee_workload", "employee_assignments"}:
        proj_by_id = {p["project_id"]: p for p in projects}
        asn_by_emp: dict[str, list[dict[str, Any]]] = {}
        for a in assignments:
            asn_by_emp.setdefault(a["employee_id"], []).append(a)

        rows = []
        for e in employees:
            if dept_q and dept_q not in str(e.get("department", "")).lower():
                continue
            if emp_id_q and str(e.get("employee_id", "")).lower() != emp_id_q:
                continue
            if emp_name_q and not _matches_employee_name(emp_name_q, e.get("name")):
                continue
            emp_asns = asn_by_emp.get(e["employee_id"], [])
            active_pending = sum(
                1 for a in emp_asns
                if proj_by_id.get(a["project_id"], {}).get("status") in {"active", "pending", "delayed"}
            )
            total_alloc = sum(int(a.get("allocation_pct", 0)) for a in emp_asns)
            status_lbl = "Overallocated" if (total_alloc > 100 or active_pending > int(e.get("max_concurrent_projects", 2))) else ("High" if total_alloc >= 80 else "Balanced")
            rows.append(
                {
                    "employee_id": e["employee_id"],
                    "name": e["name"],
                    "department": e["department"],
                    "role": e["role"],
                    "assigned_projects": ", ".join(a["project_id"] for a in emp_asns) or "None",
                    "active_pending_count": active_pending,
                    "total_allocation_pct": total_alloc,
                    "workload_status": status_lbl,
                }
            )
        cols = ["employee_id", "name", "department", "role", "assigned_projects", "active_pending_count", "total_allocation_pct", "workload_status"]
        rows = _apply_sort(rows, sort_by, "employee_id")
        dept_alloc: dict[str, list[int]] = {}
        for r in rows:
            dept_alloc.setdefault(str(r["department"]), []).append(int(r["total_allocation_pct"]))
        secondary_title = "Average Allocation by Department"
        secondary_cols = ["department", "avg_allocation_pct"]
        secondary_rows = [
            {"department": k, "avg_allocation_pct": round(sum(v) / len(v), 1)}
            for k, v in sorted(dept_alloc.items())
        ]
        summary = {
            "employees_evaluated": len(rows),
            "overallocated_employees": sum(1 for r in rows if r["workload_status"] == "Overallocated"),
            "high_utilization_employees": sum(1 for r in rows if r["workload_status"] == "High"),
            "average_allocation_pct": round(sum(int(r["total_allocation_pct"]) for r in rows) / len(rows), 1) if rows else 0.0,
        }
        title = "Employee Workload & Assignment Report"

    elif resolved_type == "project_completion":
        filtered = [p for p in projects if _match_proj(p)]
        cols = ["project_id", "project_name", "department", "status", "completion_pct", "start_date", "deadline"]
        rows = _apply_sort([{c: p.get(c) for c in cols} for p in filtered], sort_by, "completion_pct")
        summary = {
            "projects_evaluated": len(filtered),
            "completed_count": sum(1 for p in filtered if int(p.get("completion_pct", 0)) == 100),
            "average_completion_pct": round(sum(float(p.get("completion_pct", 0)) for p in filtered) / len(filtered), 1) if filtered else 0.0,
        }
        title = "Project Completion Summary Report"

    elif resolved_type == "budget_utilization":
        filtered = [p for p in projects if _match_proj(p)]
        rows = []
        for p in filtered:
            b = float(p.get("budget_usd", 0.0))
            s = float(p.get("spent_usd", 0.0))
            util = round((s / b) * 100.0, 1) if b > 0 else 0.0
            rows.append(
                {
                    "project_id": p["project_id"],
                    "project_name": p["project_name"],
                    "department": p["department"],
                    "status": p["status"],
                    "budget_usd": round(b, 2),
                    "spent_usd": round(s, 2),
                    "variance_usd": round(b - s, 2),
                    "utilization_pct": util,
                }
            )
        cols = ["project_id", "project_name", "department", "status", "budget_usd", "spent_usd", "variance_usd", "utilization_pct"]
        rows = _apply_sort(rows, sort_by, "department")
        dept_spend: dict[str, float] = {}
        for r in rows:
            dept_spend[str(r["department"])] = round(dept_spend.get(str(r["department"]), 0.0) + float(r["spent_usd"]), 2)
        secondary_title = "Total Spend by Department (USD)"
        secondary_cols = ["department", "spent_usd"]
        secondary_rows = [{"department": k, "spent_usd": v} for k, v in sorted(dept_spend.items())]
        tot_b = round(sum(float(r["budget_usd"]) for r in rows), 2)
        tot_s = round(sum(float(r["spent_usd"]) for r in rows), 2)
        summary = {
            "projects_evaluated": len(rows),
            "total_budget_usd": tot_b,
            "total_spent_usd": tot_s,
            "remaining_budget_usd": round(tot_b - tot_s, 2),
            "overall_utilization_pct": round((tot_s / tot_b) * 100.0, 1) if tot_b > 0 else 0.0,
        }
        title = "Project Budget Utilization Report"

    elif resolved_type == "compliance":
        proj_by_id = {p["project_id"]: p for p in projects}
        asn_by_emp: dict[str, list[dict[str, Any]]] = {}
        for a in assignments:
            asn_by_emp.setdefault(a["employee_id"], []).append(a)
        rows = []
        for e in employees:
            if dept_q and dept_q not in str(e.get("department", "")).lower():
                continue
            if emp_id_q and str(e.get("employee_id", "")).lower() != emp_id_q:
                continue
            if emp_name_q and not _matches_employee_name(emp_name_q, e.get("name")):
                continue
            emp_asns = asn_by_emp.get(e["employee_id"], [])
            emp_projs = [proj_by_id[a["project_id"]] for a in emp_asns if a["project_id"] in proj_by_id]
            active_or_pending = sum(1 for p in emp_projs if p.get("status") in {"active", "pending"})
            pending_cnt = sum(1 for p in emp_projs if p.get("status") == "pending")
            total_alloc = sum(int(a.get("allocation_pct", 0)) for a in emp_asns)
            violations: list[str] = []
            if active_or_pending > 2:
                violations.append(f"active+pending={active_or_pending} (>2 limit)")
            if pending_cnt > 1:
                violations.append(f"pending={pending_cnt} (>1 limit)")
            if total_alloc > 100:
                violations.append(f"allocation={total_alloc}% (>100%)")
            rows.append(
                {
                    "employee_id": e["employee_id"],
                    "name": e["name"],
                    "department": e["department"],
                    "active_or_pending_projects": active_or_pending,
                    "pending_projects": pending_cnt,
                    "total_allocation_pct": total_alloc,
                    "compliance_status": "Non-Compliant" if violations else "Compliant",
                    "finding_detail": "; ".join(violations) if violations else "Within allocation policy limits",
                }
            )
        cols = ["employee_id", "name", "department", "active_or_pending_projects", "pending_projects", "total_allocation_pct", "compliance_status", "finding_detail"]
        rows = _apply_sort(rows, sort_by, "employee_id")
        comp_cnt = sum(1 for r in rows if r["compliance_status"] == "Compliant")
        non_comp = len(rows) - comp_cnt
        secondary_title = "Compliance Summary"
        secondary_cols = ["status", "employee_count"]
        secondary_rows = [{"status": "Compliant", "employee_count": comp_cnt}, {"status": "Non-Compliant", "employee_count": non_comp}]
        if not policy_notes:
            policy_notes.append(
                "Policy Rule (Section 2.1): Engineers may hold at most 2 concurrent active/pending projects and at most 1 pending project; allocations > 100% require escalation."
            )
        summary = {
            "employees_audited": len(rows),
            "compliant_employees": comp_cnt,
            "non_compliant_employees": non_comp,
            "compliance_rate_pct": round((comp_cnt / len(rows)) * 100.0, 1) if rows else 0.0,
        }
        title = "Project Allocation Compliance Report"

    elif resolved_type in {"weekly_activity", "monthly_activity"}:
        filtered_ts = []
        for ts in timesheets:
            if dept_q and dept_q not in str(ts.get("department", "")).lower():
                continue
            if emp_id_q and str(ts.get("employee_id", "")).lower() != emp_id_q:
                continue
            if emp_name_q and not _matches_employee_name(emp_name_q, ts.get("employee_name")):
                continue
            if proj_id_q and str(ts.get("project_id", "")).lower() != proj_id_q:
                continue
            if proj_name_q and proj_name_q not in str(ts.get("project_name", "")).lower():
                continue
            if not _in_date_window(ts.get("work_date"), s_dt, e_dt):
                continue
            filtered_ts.append(ts)
        cols = ["timesheet_id", "work_date", "employee_name", "department", "project_id", "hours", "entry_type", "approval_status"]
        rows = _apply_sort([{c: t.get(c) for c in cols} for t in filtered_ts], sort_by, "work_date")
        dept_hours: dict[str, float] = {}
        for r in rows:
            d = str(r["department"])
            dept_hours[d] = round(dept_hours.get(d, 0.0) + float(r.get("hours", 0.0)), 1)
        secondary_title = "Logged Hours by Department"
        secondary_cols = ["department", "total_hours"]
        secondary_rows = [{"department": k, "total_hours": v} for k, v in sorted(dept_hours.items())]
        total_h = round(sum(float(t.get("hours", 0.0)) for t in filtered_ts), 1)
        bill_h = round(sum(float(t.get("hours", 0.0)) for t in filtered_ts if t.get("billable")), 1)
        summary = {
            "timesheet_entries": len(filtered_ts),
            "total_logged_hours": total_h,
            "billable_hours": bill_h,
            "non_billable_hours": round(total_h - bill_h, 1),
            "approved_entries": sum(1 for t in filtered_ts if t.get("approval_status") == "approved"),
            "pending_entries": sum(1 for t in filtered_ts if t.get("approval_status") in {"submitted", "pending_approval"}),
        }
        if not (s_dt or e_dt):
            window_lbl = "Timesheet Summary Report"
        else:
            window_lbl = "Weekly Activity Report" if resolved_type == "weekly_activity" else "Monthly Activity & Performance Report"
        title = window_lbl

    else:  # task_status
        proj_dept = {p["project_id"]: p.get("department", "") for p in projects}
        filtered_tasks = []
        for t in tasks:
            t_dept = proj_dept.get(t.get("project_id", ""), "")
            if dept_q and dept_q not in str(t_dept).lower():
                continue
            if emp_id_q and str(t.get("assignee_id", "")).lower() != emp_id_q:
                continue
            if emp_name_q and not _matches_employee_name(emp_name_q, t.get("assignee")):
                continue
            if proj_id_q and str(t.get("project_id", "")).lower() != proj_id_q:
                continue
            if proj_name_q and proj_name_q not in str(t.get("project_name", "")).lower():
                continue
            if tstatus_q and tstatus_q != "all":
                if tstatus_q == "overdue":
                    if not t.get("is_overdue"):
                        continue
                elif str(t.get("status", "")).lower() != tstatus_q:
                    continue
            if (s_dt or e_dt) and not _in_date_window(t.get("due_date"), s_dt, e_dt):
                continue
            filtered_tasks.append(t)
        cols = ["task_id", "title", "project_name", "assignee", "status", "priority", "completion_pct", "due_date"]
        rows = _apply_sort([{c: t.get(c) for c in cols} for t in filtered_tasks], sort_by, "task_id")
        st_counts: dict[str, int] = {}
        for t in filtered_tasks:
            s = str(t.get("status", "unknown"))
            st_counts[s] = st_counts.get(s, 0) + 1
        secondary_title = "Tasks by Status"
        secondary_cols = ["status", "task_count"]
        secondary_rows = [{"status": k, "task_count": v} for k, v in sorted(st_counts.items())]
        summary = {
            "total_tasks": len(filtered_tasks),
            "pending_tasks": sum(1 for t in filtered_tasks if t.get("status") == "pending"),
            "in_progress_tasks": sum(1 for t in filtered_tasks if t.get("status") == "in_progress"),
            "completed_tasks": sum(1 for t in filtered_tasks if t.get("status") == "completed"),
            "overdue_tasks": sum(1 for t in filtered_tasks if t.get("is_overdue")),
        }
        title = "Task Status & Productivity Report"

    clean_rows = _sanitize_rows(rows, pii_redactor)
    clean_sec_rows = _sanitize_rows(secondary_rows, pii_redactor)
    filter_summary = ", ".join(f"{k}={v}" for k, v in filters_applied.items()) or "All workspace records"

    return ReportDataBundle(
        title=title,
        subtitle=f"Filters: {filter_summary}",
        report_type=resolved_type,
        generated_at=now_iso,
        filters_applied=filters_applied,
        summary_metrics=summary,
        columns=cols,
        rows=clean_rows,
        secondary_title=secondary_title,
        secondary_columns=secondary_cols,
        secondary_rows=clean_sec_rows,
        policy_notes=[_sanitize_value(n, pii_redactor) for n in policy_notes],
        citations=citations,
        is_synthetic=True,
    )
