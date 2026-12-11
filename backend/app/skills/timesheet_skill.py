"""Timesheet management skill executed by the custom SkillBasedAgent."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
import re
from types import MappingProxyType
from typing import Any
import uuid

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.services.timesheet_service import TimesheetEntryInput, TimesheetService
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.providers.workplace_store import WorkplaceDataset, load_workplace_dataset
from app.skills.schemas import (
    ExecutionContext,
    SkillOperationSpec,
    SkillResult,
    TimesheetSkillInput,
    TimesheetSkillOutput,
)

_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def resolve_relative_date(raw_date: str | None, *, reference_date: date | None = None) -> str:
    """Resolve natural-language date expressions ('yesterday', 'Monday', ISO) to YYYY-MM-DD."""
    today = reference_date or date.today()
    if not raw_date or not raw_date.strip():
        return today.isoformat()
    low = raw_date.strip().casefold()
    iso_match = _ISO_DATE_RE.search(low)
    if iso_match:
        return iso_match.group(1)
    if "today" in low:
        return today.isoformat()
    if "yesterday" in low:
        return (today - timedelta(days=1)).isoformat()
    for name, idx in _WEEKDAYS.items():
        if name in low:
            delta = (today.weekday() - idx) % 7
            return (today - timedelta(days=delta)).isoformat()
    return today.isoformat()


def resolve_date_range(
    *,
    time_period: str | None,
    start_date: str | None,
    end_date: str | None,
    raw_query: str | None = None,
    reference_date: date | None = None,
) -> tuple[str | None, str | None]:
    """Resolve week/month/last-30-days filters into ISO [start_date, end_date]."""
    if start_date or end_date:
        return start_date, end_date
    today = reference_date or date.today()
    hint = f"{time_period or ''} {raw_query or ''}".casefold()
    if "this week" in hint or "weekly" in hint:
        monday = today - timedelta(days=today.weekday())
        return monday.isoformat(), today.isoformat()
    if "last 30" in hint or "past 30" in hint:
        return (today - timedelta(days=30)).isoformat(), today.isoformat()
    if "this month" in hint or "monthly" in hint:
        return today.replace(day=1).isoformat(), today.isoformat()
    if "yesterday" in hint:
        yday = (today - timedelta(days=1)).isoformat()
        return yday, yday
    return None, None


class TimesheetSkill(BaseSkill):
    """Natural-language synthetic timesheet logging, editing, submission, and simulated approval."""

    _OPERATIONS: dict[IntentName, SkillOperationSpec] = {
        IntentName.LOG_TIMESHEET: SkillOperationSpec(
            operation="log_timesheet",
            entity_arg_map={
                "project_name": "project_name",
                "project_id": "project_id",
                "task_id": "task_id",
                "department_name": "department_name",
                "hours": "hours",
                "start_time": "start_time",
                "end_time": "end_time",
                "break_minutes": "break_minutes",
                "work_date": "work_date",
                "billable": "billable",
                "work_description": "work_description",
            },
            query_fallback_arg="raw_query",
        ),
        IntentName.VIEW_TIMESHEETS: SkillOperationSpec(
            operation="view_timesheets",
            entity_arg_map={
                "timesheet_id": "timesheet_id",
                "project_name": "project_name",
                "project_id": "project_id",
                "department_name": "department_name",
                "time_period": "time_period",
                "start_date": "start_date",
                "end_date": "end_date",
                "billable": "billable",
                "timesheet_status": "timesheet_status",
                "group_by": "group_by",
            },
            query_fallback_arg="raw_query",
        ),
        IntentName.UPDATE_TIMESHEET: SkillOperationSpec(
            operation="update_timesheet",
            entity_arg_map={
                "timesheet_id": "timesheet_id",
                "project_name": "project_name",
                "project_id": "project_id",
                "hours": "hours",
                "start_time": "start_time",
                "end_time": "end_time",
                "break_minutes": "break_minutes",
                "work_date": "work_date",
                "billable": "billable",
                "work_description": "work_description",
                "timesheet_action": "timesheet_action",
            },
            query_fallback_arg="raw_query",
        ),
        IntentName.SUBMIT_TIMESHEET: SkillOperationSpec(
            operation="submit_timesheet",
            entity_arg_map={
                "timesheet_id": "timesheet_id",
                "time_period": "time_period",
                "start_date": "start_date",
                "end_date": "end_date",
            },
            query_fallback_arg="raw_query",
        ),
        IntentName.APPROVE_TIMESHEET: SkillOperationSpec(
            operation="approve_timesheet",
            entity_arg_map={
                "timesheet_id": "timesheet_id",
                "timesheet_action": "timesheet_action",
                "rejection_reason": "rejection_reason",
                "department_name": "department_name",
            },
            query_fallback_arg="raw_query",
        ),
    }

    def __init__(
        self,
        service: TimesheetService | None = None,
        *,
        dataset: WorkplaceDataset | None = None,
        require_authenticated_principal: bool = False,
        enabled: bool = True,
    ) -> None:
        self._service = service
        self._dataset = dataset if dataset is not None else load_workplace_dataset()
        self._require_authenticated_principal = require_authenticated_principal
        self._enabled = enabled

    @property
    def name(self) -> str:
        return "timesheet"

    @property
    def description(self) -> str:
        return (
            "Create, view, edit, submit, and run simulated manager approvals for "
            "session-scoped synthetic employee timesheets."
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def priority(self) -> int:
        return 35

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS.keys())

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("timesheet:manage",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return TimesheetSkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return TimesheetSkillOutput

    def _resolve_project(
        self,
        *,
        project_id: str | None,
        project_name: str | None,
    ) -> dict[str, Any]:
        if self._dataset is None or not self._dataset.projects:
            raise SkillExecutionError("Synthetic workplace project directory is unavailable.")
        projects = self._dataset.projects
        if project_id:
            match = next(
                (p for p in projects if str(p.get("project_id", "")).casefold() == project_id.strip().casefold()),
                None,
            )
            if match:
                return dict(match)
        if project_name:
            q = project_name.strip().casefold()
            exact = [p for p in projects if str(p.get("project_name", "")).casefold() == q]
            if len(exact) == 1:
                return dict(exact[0])
            partial = [p for p in projects if q in str(p.get("project_name", "")).casefold()]
            if partial:
                return dict(partial[0])
        raise SkillExecutionError(
            f"Could not find a matching synthetic project for '{project_id or project_name}'."
        )

    async def execute(self, skill_input: BaseModel, context: ExecutionContext) -> SkillResult:
        if self._service is None:
            raise SkillExecutionError("Timesheet persistence is not configured.")
        if self._require_authenticated_principal and (not context.authenticated or not context.principal_id):
            raise SkillExecutionError("Authenticated demo session is required for timesheet operations.")

        try:
            values = TimesheetSkillInput.model_validate(skill_input)
        except ValidationError as exc:
            raise SkillExecutionError("Invalid timesheet parameters.") from exc

        owner = context.principal_id or "local-demo"
        op = values.operation

        if op == "log_timesheet":
            proj = self._resolve_project(project_id=values.project_id, project_name=values.project_name)
            wdate = resolve_relative_date(values.work_date or values.raw_query)
            billable = values.billable if values.billable is not None else True
            if values.raw_query and "non-billable" in values.raw_query.casefold():
                billable = False
            try:
                entry = self._service.create(
                    TimesheetEntryInput(
                        project_id=str(proj["project_id"]),
                        project_name=str(proj["project_name"]),
                        task_id=values.task_id,
                        department=str(proj.get("department") or values.department_name or "AI Engineering"),
                        work_date=wdate,
                        start_time=values.start_time,
                        end_time=values.end_time,
                        break_minutes=values.break_minutes or 0,
                        hours=values.hours,
                        billable=billable,
                        description=values.work_description or f"Synthetic work logged on {proj['project_name']}",
                    ),
                    owner_principal=owner,
                    actor_principal=owner,
                )
            except ValueError as exc:
                raise SkillExecutionError(str(exc)) from exc
            out = TimesheetSkillOutput(
                operation="log_timesheet",
                entry=entry.model_dump(mode="json", exclude={"owner_principal"}),
                summary={"timesheet_id": entry.id, "hours": entry.hours, "work_date": entry.work_date},
            )
            return SkillResult(
                skill_name=self.name,
                operation=op,
                summary=f"Logged {entry.hours}h on {entry.project_name} ({entry.project_id}) for {entry.work_date} [{entry.id}].",
                data=out.model_dump(mode="json"),
                sources=["synthetic_demo_database:timesheets"],
                is_synthetic=True,
            )

        if op == "view_timesheets":
            s_date, e_date = resolve_date_range(
                time_period=values.time_period,
                start_date=values.start_date,
                end_date=values.end_date,
                raw_query=values.raw_query,
            )
            proj_id = values.project_id
            if not proj_id and values.project_name:
                proj = self._resolve_project(project_id=None, project_name=values.project_name)
                proj_id = str(proj["project_id"])
            status_filter = values.timesheet_status
            if not status_filter and values.raw_query and "pending" in values.raw_query.casefold():
                status_filter = "pending_approval"
            billable_filter = values.billable
            if billable_filter is None and values.raw_query and "billable" in values.raw_query.casefold():
                billable_filter = "non-billable" not in values.raw_query.casefold()

            try:
                entries = self._service.list(
                    owner,
                    project_id=proj_id,
                    department=values.department_name,
                    approval_status=status_filter,
                    start_date=s_date,
                    end_date=e_date,
                    billable=billable_filter,
                )
                summary = self._service.summarize(
                    owner,
                    project_id=proj_id,
                    department=values.department_name,
                    start_date=s_date,
                    end_date=e_date,
                    include_dataset_baseline=True,
                )
            except ValueError as exc:
                raise SkillExecutionError(str(exc)) from exc

            out = TimesheetSkillOutput(
                operation="view_timesheets",
                entries=[e.model_dump(mode="json", exclude={"owner_principal"}) for e in entries],
                summary=summary,
            )
            return SkillResult(
                skill_name=self.name,
                operation=op,
                summary=(
                    f"Retrieved {len(entries)} session timesheet entry(ies) and {summary['total_entries_count']} "
                    f"total synthetic records ({summary['total_hours']}h total, {summary['billable_hours']}h billable)."
                ),
                data=out.model_dump(mode="json"),
                sources=["synthetic_demo_database:timesheets"],
                is_synthetic=True,
            )

        if op == "update_timesheet":
            target_id = values.timesheet_id
            if not target_id:
                entries = self._service.list(owner)
                if values.work_date or values.raw_query:
                    target_date = resolve_relative_date(values.work_date or values.raw_query)
                    dated = [e for e in entries if e.work_date == target_date]
                    target = dated[0] if dated else (entries[0] if entries else None)
                else:
                    target = entries[0] if entries else None
                if target is None:
                    raise SkillExecutionError("No session timesheet entry found to update. Log an entry first.")
                target_id = target.id
            else:
                try:
                    target = self._service.get(target_id, owner)
                except KeyError as exc:
                    raise SkillExecutionError("Timesheet entry was not found in this session.") from exc

            if (values.timesheet_action or "").strip().casefold() == "delete":
                try:
                    self._service.delete(target.id, owner, actor_principal=owner)
                except (KeyError, ValueError) as exc:
                    raise SkillExecutionError(str(exc)) from exc
                out = TimesheetSkillOutput(
                    operation="update_timesheet",
                    summary={"deleted_id": target.id},
                )
                return SkillResult(
                    skill_name=self.name,
                    operation=op,
                    summary=f"Deleted timesheet entry {target.id}.",
                    data=out.model_dump(mode="json"),
                    sources=["synthetic_demo_database:timesheets"],
                    is_synthetic=True,
                )

            proj_id = target.project_id
            proj_name = target.project_name
            dept = target.department
            if values.project_id or values.project_name:
                proj = self._resolve_project(project_id=values.project_id, project_name=values.project_name)
                proj_id = str(proj["project_id"])
                proj_name = str(proj["project_name"])
                dept = str(proj.get("department") or dept)

            try:
                updated = self._service.update(
                    target.id,
                    TimesheetEntryInput(
                        project_id=proj_id,
                        project_name=proj_name,
                        task_id=target.task_id,
                        employee_id=target.employee_id,
                        employee_name=target.employee_name,
                        department=dept,
                        work_date=resolve_relative_date(values.work_date) if values.work_date else target.work_date,
                        start_time=values.start_time if values.start_time is not None else target.start_time,
                        end_time=values.end_time if values.end_time is not None else target.end_time,
                        break_minutes=values.break_minutes if values.break_minutes is not None else target.break_minutes,
                        hours=values.hours if values.hours is not None else target.hours,
                        billable=values.billable if values.billable is not None else target.billable,
                        entry_type=target.entry_type,
                        description=values.work_description or target.description,
                    ),
                    owner_principal=owner,
                    actor_principal=owner,
                )
            except (KeyError, ValueError) as exc:
                raise SkillExecutionError(str(exc)) from exc

            out = TimesheetSkillOutput(
                operation="update_timesheet",
                entry=updated.model_dump(mode="json", exclude={"owner_principal"}),
                summary={"timesheet_id": updated.id, "version": updated.version, "hours": updated.hours},
            )
            return SkillResult(
                skill_name=self.name,
                operation=op,
                summary=f"Updated timesheet entry {updated.id} to v{updated.version} ({updated.hours}h on {updated.work_date}).",
                data=out.model_dump(mode="json"),
                sources=["synthetic_demo_database:timesheets"],
                is_synthetic=True,
            )

        if op == "submit_timesheet":
            if values.timesheet_id:
                target_ids = [values.timesheet_id]
            else:
                s_date, e_date = resolve_date_range(
                    time_period=values.time_period or "this week",
                    start_date=values.start_date,
                    end_date=values.end_date,
                    raw_query=values.raw_query,
                )
                candidates = self._service.list(owner, start_date=s_date, end_date=e_date)
                eligible = [
                    e for e in candidates if e.approval_status in {"draft", "returned_for_correction", "rejected"}
                ]
                if not eligible and s_date:
                    # Fallback to all draft entries in the session if date window had none
                    eligible = [
                        e
                        for e in self._service.list(owner)
                        if e.approval_status in {"draft", "returned_for_correction", "rejected"}
                    ]
                if not eligible:
                    raise SkillExecutionError("No draft or returned timesheet entries available to submit.")
                target_ids = [e.id for e in eligible]

            try:
                submitted = self._service.submit(
                    target_ids,
                    owner_principal=owner,
                    actor_principal=owner,
                    idempotency_key=f"sub_{uuid.uuid4().hex[:12]}",
                )
            except (KeyError, ValueError) as exc:
                raise SkillExecutionError(str(exc)) from exc

            out = TimesheetSkillOutput(
                operation="submit_timesheet",
                entries=[e.model_dump(mode="json", exclude={"owner_principal"}) for e in submitted],
                summary={"submitted_count": len(submitted), "entry_ids": [e.id for e in submitted]},
            )
            return SkillResult(
                skill_name=self.name,
                operation=op,
                summary=f"Submitted {len(submitted)} timesheet entry(ies) for simulated manager approval.",
                data=out.model_dump(mode="json"),
                sources=["synthetic_demo_database:timesheets"],
                is_synthetic=True,
            )

        # approve_timesheet
        action = (values.timesheet_action or "approve").strip().casefold()
        if values.raw_query:
            q_low = values.raw_query.casefold()
            if "reject" in q_low:
                action = "reject"
            elif "return" in q_low or "correction" in q_low:
                action = "return_for_correction"
            elif "reopen" in q_low:
                action = "reopen"

        target_id = values.timesheet_id
        if not target_id:
            status_wanted = "approved" if action == "reopen" else "pending_approval"
            candidates = self._service.list(owner, approval_status=status_wanted)
            if not candidates:
                raise SkillExecutionError(f"No timesheet entry with status '{status_wanted}' found in this session.")
            target_id = candidates[0].id

        try:
            if action == "reject":
                decided = self._service.reject(
                    target_id,
                    values.rejection_reason or "Rejected in simulated demo approval workflow.",
                    owner_principal=owner,
                    actor_principal=owner,
                )
            elif action == "return_for_correction":
                decided = self._service.return_for_correction(
                    target_id,
                    values.rejection_reason or "Returned for correction in simulated demo workflow.",
                    owner_principal=owner,
                    actor_principal=owner,
                )
            elif action == "reopen":
                decided = self._service.reopen(target_id, owner_principal=owner, actor_principal=owner)
            else:
                decided = self._service.approve(target_id, owner_principal=owner, actor_principal=owner)
        except (KeyError, ValueError) as exc:
            raise SkillExecutionError(str(exc)) from exc

        out = TimesheetSkillOutput(
            operation="approve_timesheet",
            entry=decided.model_dump(mode="json", exclude={"owner_principal"}),
            summary={"timesheet_id": decided.id, "approval_status": decided.approval_status, "simulated": True},
        )
        return SkillResult(
            skill_name=self.name,
            operation=op,
            summary=(
                f"Simulated manager decision for {decided.id}: {decided.approval_status} "
                f"(manager: {decided.manager_name or 'Demo Manager'})."
            ),
            data=out.model_dump(mode="json"),
            sources=["synthetic_demo_database:timesheets"],
            is_synthetic=True,
        )
