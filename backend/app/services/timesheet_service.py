"""Persistent session-scoped timesheet service with SQLite dev and Neon PostgreSQL support."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from app.skills.providers.workplace_store import WorkplaceDataset, load_workplace_dataset

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MAX_DAILY_HOURS = 16.0
MAX_WEEKLY_HOURS = 60.0


class TimesheetEntryInput(BaseModel):
    """Validated input for creating or updating a synthetic timesheet entry."""

    project_id: str = Field(min_length=2, max_length=64)
    project_name: str = Field(min_length=1, max_length=200)
    task_id: str | None = Field(default=None, max_length=64)
    employee_id: str = Field(default="EMP-101", min_length=2, max_length=64)
    employee_name: str = Field(default="Rohit Sharma", min_length=1, max_length=120)
    department: str = Field(default="AI Engineering", min_length=1, max_length=120)
    work_date: str = Field(min_length=10, max_length=10)
    start_time: str | None = Field(default=None, max_length=5)
    end_time: str | None = Field(default=None, max_length=5)
    break_minutes: int = Field(default=0, ge=0, le=480)
    hours: float | None = Field(default=None, gt=0.0, le=24.0)
    billable: bool = True
    entry_type: Literal["daily", "weekly"] = "daily"
    description: str = Field(default="Workplace project work", min_length=1, max_length=2000)
    manager_id: str | None = Field(default=None, max_length=64)
    manager_name: str | None = Field(default=None, max_length=120)


class TimesheetEntry(BaseModel):
    """Persisted session-scoped timesheet entry with version and simulated approval state."""

    id: str
    owner_principal: str = "local-demo"
    employee_id: str
    employee_name: str
    department: str
    project_id: str
    project_name: str
    task_id: str | None = None
    work_date: str
    start_time: str | None = None
    end_time: str | None = None
    break_minutes: int = 0
    hours: float
    billable: bool = True
    entry_type: Literal["daily", "weekly"] = "daily"
    description: str
    submission_status: Literal["draft", "submitted", "resubmitted"] = "draft"
    approval_status: Literal[
        "draft",
        "pending_approval",
        "approved",
        "rejected",
        "returned_for_correction",
    ] = "draft"
    manager_id: str | None = None
    manager_name: str | None = None
    version: int = 1
    approval_hash: str | None = None
    rejection_reason: str | None = None
    submission_idempotency_key: str | None = None
    created_at: datetime
    updated_at: datetime
    is_synthetic: bool = True
    simulated_approval: bool = True


class TimesheetAuditEvent(BaseModel):
    """Immutable audit log record for timesheet mutations."""

    entry_id: str
    action: str
    version: int
    occurred_at: datetime
    details: str
    owner_principal: str
    actor_principal: str


def _parse_date(raw: str) -> date:
    if not _DATE_RE.match(raw):
        raise ValueError("work_date must use YYYY-MM-DD format.")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid work_date '{raw}'.") from exc


def _parse_hhmm(raw: str, label: str) -> int:
    match = _TIME_RE.match(raw.strip())
    if not match:
        raise ValueError(f"{label} must use HH:MM (24-hour) format.")
    return int(match.group(1)) * 60 + int(match.group(2))


def compute_working_hours(
    *,
    hours: float | None,
    start_time: str | None,
    end_time: str | None,
    break_minutes: int,
) -> float:
    """Deterministically compute total working hours after subtracting break duration."""
    if start_time or end_time:
        if not (start_time and end_time):
            raise ValueError("Both start_time and end_time must be supplied together.")
        start_min = _parse_hhmm(start_time, "start_time")
        end_min = _parse_hhmm(end_time, "end_time")
        if end_min <= start_min:
            raise ValueError("end_time must be later than start_time.")
        net_minutes = (end_min - start_min) - break_minutes
        if net_minutes <= 0:
            raise ValueError("Total working hours after break_minutes must be greater than zero.")
        computed = round(net_minutes / 60.0, 2)
        if computed > MAX_DAILY_HOURS:
            raise ValueError(f"Daily working hours cannot exceed {MAX_DAILY_HOURS:.0f} hours.")
        return computed

    if hours is None:
        raise ValueError("Specify working hours or both start_time and end_time.")
    net_hours = round(float(hours) - (break_minutes / 60.0), 2)
    if net_hours <= 0:
        raise ValueError("Total working hours after break_minutes must be greater than zero.")
    if net_hours > MAX_DAILY_HOURS:
        raise ValueError(f"Daily working hours cannot exceed {MAX_DAILY_HOURS:.0f} hours.")
    return net_hours


class TimesheetService:
    """Dual SQLite / Neon PostgreSQL store for session-isolated timesheet workflows."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        database_url: str | None = None,
        dataset: WorkplaceDataset | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._pg_url = database_url
        self._pool: ConnectionPool | None = None
        self._dataset = dataset if dataset is not None else load_workplace_dataset()
        self._db_path = (
            Path(db_path)
            if db_path
            else Path(__file__).resolve().parents[2] / "data" / "email_assistant.sqlite3"
        )
        if self._pg_url:
            self._pool = ConnectionPool(
                conninfo=self._pg_url,
                min_size=1,
                max_size=4,
                timeout=10.0,
                max_idle=180.0,
                configure=self._configure_pg_conn,
                kwargs={"row_factory": dict_row, "connect_timeout": 10},
            )
        self._init_schema()

    @staticmethod
    def _configure_pg_conn(conn: psycopg.Connection[Any]) -> None:
        conn.execute("SET search_path TO email_assistant, public")
        conn.commit()

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    @contextmanager
    def _tx(self):
        with self._lock:
            if self._pool is not None:
                with self._pool.connection() as conn:
                    with conn.transaction():
                        def exec_fn(sql: str, params: tuple[Any, ...] = ()):
                            return conn.execute(sql.replace("?", "%s"), params)

                        yield exec_fn
                return

            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                with conn:
                    yield conn.execute
            finally:
                conn.close()

    def _init_schema(self) -> None:
        if self._pg_url:
            # Neon/PostgreSQL schema is applied via backend/db/timesheet_schema.sql
            # or created idempotently if email_app_role has privileges.
            try:
                with self._tx() as exec_fn:
                    exec_fn(
                        """
                        CREATE TABLE IF NOT EXISTS timesheet_entries (
                            id text PRIMARY KEY,
                            payload text NOT NULL,
                            updated_at timestamptz NOT NULL,
                            owner_principal text NOT NULL
                        )
                        """
                    )
                    exec_fn(
                        """
                        CREATE TABLE IF NOT EXISTS timesheet_entry_versions (
                            entry_id text NOT NULL,
                            version integer NOT NULL,
                            payload text NOT NULL,
                            created_at timestamptz NOT NULL,
                            PRIMARY KEY (entry_id, version)
                        )
                        """
                    )
                    exec_fn(
                        """
                        CREATE TABLE IF NOT EXISTS timesheet_approvals (
                            entry_id text NOT NULL,
                            version integer NOT NULL,
                            approval_hash char(64) NOT NULL,
                            decision text NOT NULL,
                            reason text,
                            decided_at timestamptz NOT NULL,
                            PRIMARY KEY (entry_id, version, decision)
                        )
                        """
                    )
                    exec_fn(
                        """
                        CREATE TABLE IF NOT EXISTS timesheet_audit_events (
                            event_id bigserial PRIMARY KEY,
                            entry_id text NOT NULL,
                            action text NOT NULL,
                            version integer NOT NULL,
                            occurred_at timestamptz NOT NULL,
                            details text NOT NULL,
                            owner_principal text NOT NULL,
                            actor_principal text NOT NULL
                        )
                        """
                    )
                return
            except Exception:
                # If runtime role lacks DDL privileges, tables must already exist via migration.
                return

        with self._tx() as exec_fn:
            exec_fn(
                """
                CREATE TABLE IF NOT EXISTS timesheet_entries (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    owner_principal TEXT NOT NULL
                )
                """
            )
            exec_fn(
                """
                CREATE TABLE IF NOT EXISTS timesheet_entry_versions (
                    entry_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (entry_id, version)
                )
                """
            )
            exec_fn(
                """
                CREATE TABLE IF NOT EXISTS timesheet_approvals (
                    entry_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    approval_hash TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason TEXT,
                    decided_at TEXT NOT NULL,
                    PRIMARY KEY (entry_id, version, decision)
                )
                """
            )
            exec_fn(
                """
                CREATE TABLE IF NOT EXISTS timesheet_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details TEXT NOT NULL,
                    owner_principal TEXT NOT NULL,
                    actor_principal TEXT NOT NULL
                )
                """
            )

    def _resolve_manager(self, department: str) -> tuple[str | None, str | None]:
        if self._dataset is None:
            return None, "Rohit Sharma (Simulated Demo Manager)"
        dept_match = next(
            (
                d
                for d in self._dataset.departments
                if str(d.get("department_name", "")).casefold() == department.casefold()
            ),
            None,
        )
        head_name = str(dept_match.get("head")) if dept_match and dept_match.get("head") else "Rohit Sharma"
        emp_match = next(
            (e for e in self._dataset.employees if str(e.get("name", "")).casefold() == head_name.casefold()),
            None,
        )
        head_id = str(emp_match.get("employee_id")) if emp_match and emp_match.get("employee_id") else "EMP-101"
        return head_id, head_name

    @staticmethod
    def _digest(entry: TimesheetEntry) -> str:
        content = entry.model_dump(
            exclude={
                "submission_status",
                "approval_status",
                "approval_hash",
                "rejection_reason",
                "submission_idempotency_key",
                "created_at",
                "updated_at",
            }
        )
        return hashlib.sha256(repr(sorted(content.items())).encode()).hexdigest()

    def _persist_in_tx(
        self,
        exec_fn,
        entry: TimesheetEntry,
        action: str,
        *,
        actor_principal: str | None = None,
        details: str | None = None,
    ) -> None:
        payload_json = entry.model_dump_json()
        now_iso = datetime.now(timezone.utc).isoformat()
        exec_fn(
            "INSERT INTO timesheet_entries (id, payload, updated_at, owner_principal) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
            (entry.id, payload_json, now_iso, entry.owner_principal),
        )
        exec_fn(
            "INSERT INTO timesheet_entry_versions (entry_id, version, payload, created_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(entry_id, version) DO UPDATE SET payload = excluded.payload",
            (entry.id, entry.version, payload_json, now_iso),
        )
        exec_fn(
            "INSERT INTO timesheet_audit_events "
            "(entry_id, action, version, occurred_at, details, owner_principal, actor_principal) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                entry.id,
                action,
                entry.version,
                now_iso,
                details or f"{action} v{entry.version} ({entry.hours}h on {entry.project_id})",
                entry.owner_principal,
                actor_principal or entry.owner_principal,
            ),
        )

    def _get_locked(self, exec_fn, entry_id: str, owner_principal: str | None = None) -> TimesheetEntry:
        row = exec_fn(
            "SELECT payload, owner_principal FROM timesheet_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if row is None:
            raise KeyError(entry_id)
        if owner_principal is not None and row["owner_principal"] != owner_principal:
            raise KeyError(entry_id)
        return TimesheetEntry.model_validate_json(row["payload"])

    def _validate_hour_limits_in_tx(
        self,
        exec_fn,
        *,
        owner_principal: str,
        employee_id: str,
        work_date: str,
        new_hours: float,
        exclude_entry_id: str | None = None,
    ) -> None:
        target_dt = _parse_date(work_date)
        week_start = target_dt - timedelta(days=target_dt.weekday())
        week_end = week_start + timedelta(days=6)
        rows = exec_fn(
            "SELECT id, payload FROM timesheet_entries WHERE owner_principal = ?",
            (owner_principal,),
        ).fetchall()
        daily_total = new_hours
        weekly_total = new_hours
        for row in rows:
            if exclude_entry_id and row["id"] == exclude_entry_id:
                continue
            item = TimesheetEntry.model_validate_json(row["payload"])
            if item.employee_id != employee_id or item.approval_status == "rejected":
                continue
            item_dt = _parse_date(item.work_date)
            if item.work_date == work_date:
                daily_total += item.hours
            if week_start <= item_dt <= week_end:
                weekly_total += item.hours
        if daily_total > MAX_DAILY_HOURS:
            raise ValueError(
                f"Daily logged total ({daily_total:.2f}h) exceeds demonstration limit of {MAX_DAILY_HOURS:.0f}h."
            )
        if weekly_total > MAX_WEEKLY_HOURS:
            raise ValueError(
                f"Weekly logged total ({weekly_total:.2f}h) exceeds demonstration limit of {MAX_WEEKLY_HOURS:.0f}h."
            )

    def create(
        self,
        payload: TimesheetEntryInput,
        *,
        owner_principal: str = "local-demo",
        actor_principal: str | None = None,
        allow_duplicate: bool = False,
    ) -> TimesheetEntry:
        _parse_date(payload.work_date)
        total_hours = compute_working_hours(
            hours=payload.hours,
            start_time=payload.start_time,
            end_time=payload.end_time,
            break_minutes=payload.break_minutes,
        )
        manager_id, manager_name = (
            (payload.manager_id, payload.manager_name)
            if payload.manager_name
            else self._resolve_manager(payload.department)
        )
        now = datetime.now(timezone.utc)
        entry = TimesheetEntry(
            id="tms_" + secrets.token_urlsafe(16),
            owner_principal=owner_principal,
            employee_id=payload.employee_id,
            employee_name=payload.employee_name,
            department=payload.department,
            project_id=payload.project_id,
            project_name=payload.project_name,
            task_id=payload.task_id,
            work_date=payload.work_date,
            start_time=payload.start_time,
            end_time=payload.end_time,
            break_minutes=payload.break_minutes,
            hours=total_hours,
            billable=payload.billable,
            entry_type=payload.entry_type,
            description=payload.description.strip(),
            manager_id=manager_id,
            manager_name=manager_name,
            created_at=now,
            updated_at=now,
        )
        with self._tx() as exec_fn:
            if not allow_duplicate:
                existing_rows = exec_fn(
                    "SELECT payload FROM timesheet_entries WHERE owner_principal = ?",
                    (owner_principal,),
                ).fetchall()
                for row in existing_rows:
                    existing = TimesheetEntry.model_validate_json(row["payload"])
                    if (
                        existing.employee_id == entry.employee_id
                        and existing.project_id == entry.project_id
                        and existing.work_date == entry.work_date
                        and existing.approval_status != "rejected"
                    ):
                        raise ValueError(
                            f"Duplicate timesheet entry detected for {entry.project_id} on {entry.work_date} ({existing.id})."
                        )
            self._validate_hour_limits_in_tx(
                exec_fn,
                owner_principal=owner_principal,
                employee_id=entry.employee_id,
                work_date=entry.work_date,
                new_hours=entry.hours,
            )
            self._persist_in_tx(exec_fn, entry, "created", actor_principal=actor_principal)
        return entry

    def get(self, entry_id: str, owner_principal: str | None = None) -> TimesheetEntry:
        with self._tx() as exec_fn:
            return self._get_locked(exec_fn, entry_id, owner_principal)

    def list(
        self,
        owner_principal: str | None = None,
        *,
        project_id: str | None = None,
        department: str | None = None,
        approval_status: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        billable: bool | None = None,
    ) -> list[TimesheetEntry]:
        if start_date:
            _parse_date(start_date)
        if end_date:
            _parse_date(end_date)
        if start_date and end_date and start_date > end_date:
            raise ValueError("start_date cannot be later than end_date.")
        with self._tx() as exec_fn:
            if owner_principal is None:
                rows = exec_fn(
                    "SELECT payload FROM timesheet_entries ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = exec_fn(
                    "SELECT payload FROM timesheet_entries WHERE owner_principal = ? ORDER BY updated_at DESC",
                    (owner_principal,),
                ).fetchall()
            items = [TimesheetEntry.model_validate_json(r["payload"]) for r in rows]

        filtered: list[TimesheetEntry] = []
        for item in items:
            if project_id and item.project_id.casefold() != project_id.casefold():
                continue
            if department and department.casefold() not in item.department.casefold():
                continue
            if approval_status and item.approval_status.casefold() != approval_status.casefold():
                continue
            if start_date and item.work_date < start_date:
                continue
            if end_date and item.work_date > end_date:
                continue
            if billable is not None and item.billable is not billable:
                continue
            filtered.append(item)
        return filtered

    def update(
        self,
        entry_id: str,
        payload: TimesheetEntryInput,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> TimesheetEntry:
        _parse_date(payload.work_date)
        total_hours = compute_working_hours(
            hours=payload.hours,
            start_time=payload.start_time,
            end_time=payload.end_time,
            break_minutes=payload.break_minutes,
        )
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, entry_id, owner_principal)
            if old.approval_status == "approved":
                raise ValueError(
                    "Approved timesheet entries cannot be modified directly. Reopen the entry for correction first."
                )
            self._validate_hour_limits_in_tx(
                exec_fn,
                owner_principal=old.owner_principal,
                employee_id=payload.employee_id,
                work_date=payload.work_date,
                new_hours=total_hours,
                exclude_entry_id=old.id,
            )
            manager_id, manager_name = (
                (payload.manager_id, payload.manager_name)
                if payload.manager_name
                else self._resolve_manager(payload.department)
            )
            updated = old.model_copy(
                update={
                    "project_id": payload.project_id,
                    "project_name": payload.project_name,
                    "task_id": payload.task_id,
                    "employee_id": payload.employee_id,
                    "employee_name": payload.employee_name,
                    "department": payload.department,
                    "work_date": payload.work_date,
                    "start_time": payload.start_time,
                    "end_time": payload.end_time,
                    "break_minutes": payload.break_minutes,
                    "hours": total_hours,
                    "billable": payload.billable,
                    "entry_type": payload.entry_type,
                    "description": payload.description.strip(),
                    "manager_id": manager_id,
                    "manager_name": manager_name,
                    "version": old.version + 1,
                    "approval_hash": None,
                    "submission_status": "draft",
                    "approval_status": (
                        "returned_for_correction"
                        if old.approval_status == "returned_for_correction"
                        else "draft"
                    ),
                    "rejection_reason": None,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            self._persist_in_tx(exec_fn, updated, "edited", actor_principal=actor_principal)
            return updated

    def delete(
        self,
        entry_id: str,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> None:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, entry_id, owner_principal)
            if old.approval_status == "approved":
                raise ValueError("Approved timesheet entries cannot be deleted.")
            self._persist_in_tx(exec_fn, old, "deleted", actor_principal=actor_principal)
            exec_fn("DELETE FROM timesheet_entries WHERE id = ?", (entry_id,))

    def submit(
        self,
        entry_ids: list[str],
        owner_principal: str | None = None,
        actor_principal: str | None = None,
        *,
        idempotency_key: str,
    ) -> list[TimesheetEntry]:
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("idempotency_key is required for timesheet submission.")
        if not entry_ids:
            raise ValueError("At least one timesheet entry ID is required for submission.")
        submitted: list[TimesheetEntry] = []
        with self._tx() as exec_fn:
            for eid in entry_ids:
                old = self._get_locked(exec_fn, eid, owner_principal)
                if old.submission_idempotency_key == idempotency_key and old.approval_status in {
                    "pending_approval",
                    "approved",
                }:
                    submitted.append(old)
                    continue
                if old.approval_status == "approved":
                    raise ValueError(f"Timesheet entry {eid} is already approved.")
                if old.approval_status == "pending_approval":
                    raise ValueError(f"Timesheet entry {eid} is already submitted and pending approval.")
                is_resubmit = old.approval_status in {"rejected", "returned_for_correction"}
                updated = old.model_copy(
                    update={
                        "submission_status": "resubmitted" if is_resubmit else "submitted",
                        "approval_status": "pending_approval",
                        "submission_idempotency_key": idempotency_key,
                        "rejection_reason": None,
                        "updated_at": datetime.now(timezone.utc),
                    }
                )
                self._persist_in_tx(
                    exec_fn,
                    updated,
                    "resubmitted" if is_resubmit else "submitted",
                    actor_principal=actor_principal,
                )
                submitted.append(updated)
        return submitted

    def approve(
        self,
        entry_id: str,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> TimesheetEntry:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, entry_id, owner_principal)
            if old.approval_status == "approved":
                return old
            if old.approval_status != "pending_approval":
                raise ValueError("Only submitted entries awaiting approval can be approved.")
            digest = self._digest(old)
            updated = old.model_copy(
                update={
                    "approval_status": "approved",
                    "approval_hash": digest,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            exec_fn(
                "INSERT INTO timesheet_approvals (entry_id, version, approval_hash, decision, reason, decided_at) "
                "VALUES (?, ?, ?, 'approved', NULL, ?) "
                "ON CONFLICT(entry_id, version, decision) DO UPDATE SET approval_hash = excluded.approval_hash",
                (updated.id, updated.version, digest, datetime.now(timezone.utc).isoformat()),
            )
            self._persist_in_tx(
                exec_fn,
                updated,
                "approved",
                actor_principal=actor_principal,
                details=f"Simulated manager approval by {updated.manager_name or 'Demo Manager'} for v{updated.version}",
            )
            return updated

    def reject(
        self,
        entry_id: str,
        reason: str,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> TimesheetEntry:
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValueError("A rejection reason is required.")
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, entry_id, owner_principal)
            if old.approval_status != "pending_approval":
                raise ValueError("Only submitted entries awaiting approval can be rejected.")
            updated = old.model_copy(
                update={
                    "approval_status": "rejected",
                    "approval_hash": None,
                    "rejection_reason": cleaned_reason[:500],
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            exec_fn(
                "INSERT INTO timesheet_approvals (entry_id, version, approval_hash, decision, reason, decided_at) "
                "VALUES (?, ?, ?, 'rejected', ?, ?) "
                "ON CONFLICT(entry_id, version, decision) DO UPDATE SET reason = excluded.reason",
                (updated.id, updated.version, self._digest(old), cleaned_reason[:500], datetime.now(timezone.utc).isoformat()),
            )
            self._persist_in_tx(
                exec_fn,
                updated,
                "rejected",
                actor_principal=actor_principal,
                details=f"Simulated manager rejection: {cleaned_reason[:200]}",
            )
            return updated

    def return_for_correction(
        self,
        entry_id: str,
        reason: str,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> TimesheetEntry:
        cleaned_reason = reason.strip() or "Please review and correct logged hours."
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, entry_id, owner_principal)
            if old.approval_status != "pending_approval":
                raise ValueError("Only submitted entries awaiting approval can be returned for correction.")
            updated = old.model_copy(
                update={
                    "approval_status": "returned_for_correction",
                    "approval_hash": None,
                    "rejection_reason": cleaned_reason[:500],
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            exec_fn(
                "INSERT INTO timesheet_approvals (entry_id, version, approval_hash, decision, reason, decided_at) "
                "VALUES (?, ?, ?, 'returned_for_correction', ?, ?) "
                "ON CONFLICT(entry_id, version, decision) DO UPDATE SET reason = excluded.reason",
                (updated.id, updated.version, self._digest(old), cleaned_reason[:500], datetime.now(timezone.utc).isoformat()),
            )
            self._persist_in_tx(
                exec_fn,
                updated,
                "returned_for_correction",
                actor_principal=actor_principal,
                details=f"Returned for correction: {cleaned_reason[:200]}",
            )
            return updated

    def reopen(
        self,
        entry_id: str,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> TimesheetEntry:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, entry_id, owner_principal)
            if old.approval_status != "approved":
                raise ValueError("Only approved entries need reopening for correction.")
            updated = old.model_copy(
                update={
                    "approval_status": "returned_for_correction",
                    "submission_status": "draft",
                    "approval_hash": None,
                    "version": old.version + 1,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
            self._persist_in_tx(
                exec_fn,
                updated,
                "reopened",
                actor_principal=actor_principal,
                details=f"Reopened approved entry as v{updated.version} for correction",
            )
            return updated

    def versions(self, entry_id: str, owner_principal: str | None = None) -> list[TimesheetEntry]:
        with self._tx() as exec_fn:
            self._get_locked(exec_fn, entry_id, owner_principal)
            rows = exec_fn(
                "SELECT payload FROM timesheet_entry_versions WHERE entry_id = ? ORDER BY version ASC",
                (entry_id,),
            ).fetchall()
            return [TimesheetEntry.model_validate_json(r["payload"]) for r in rows]

    def audit(self, entry_id: str, owner_principal: str | None = None) -> list[TimesheetAuditEvent]:
        with self._tx() as exec_fn:
            self._get_locked(exec_fn, entry_id, owner_principal)
            rows = exec_fn(
                "SELECT entry_id, action, version, occurred_at, details, owner_principal, actor_principal "
                "FROM timesheet_audit_events WHERE entry_id = ? ORDER BY event_id ASC",
                (entry_id,),
            ).fetchall()
            return [TimesheetAuditEvent.model_validate(dict(r)) for r in rows]

    def cleanup_session(self, owner_principal: str) -> int:
        """Delete all session-owned timesheet entries (used on demo session reset)."""
        entries = self.list(owner_principal)
        removed = 0
        with self._tx() as exec_fn:
            for item in entries:
                exec_fn("DELETE FROM timesheet_entries WHERE id = ?", (item.id,))
                removed += 1
        return removed

    def summarize(
        self,
        owner_principal: str,
        *,
        department: str | None = None,
        project_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        include_dataset_baseline: bool = True,
    ) -> dict[str, Any]:
        """Compute deterministic billable, non-billable, project, and department totals."""
        session_entries = self.list(
            owner_principal,
            project_id=project_id,
            department=department,
            start_date=start_date,
            end_date=end_date,
        )
        combined: list[dict[str, Any]] = [
            {
                "id": e.id,
                "project_id": e.project_id,
                "project_name": e.project_name,
                "department": e.department,
                "work_date": e.work_date,
                "hours": e.hours,
                "billable": e.billable,
                "approval_status": e.approval_status,
                "source": "session",
            }
            for e in session_entries
        ]
        if include_dataset_baseline and self._dataset is not None:
            for ts in self._dataset.timesheets:
                if project_id and str(ts.get("project_id", "")).casefold() != project_id.casefold():
                    continue
                if department and department.casefold() not in str(ts.get("department", "")).casefold():
                    continue
                wdate = str(ts.get("work_date", ""))
                if start_date and wdate < start_date:
                    continue
                if end_date and wdate > end_date:
                    continue
                combined.append(
                    {
                        "id": ts.get("timesheet_id"),
                        "project_id": ts.get("project_id"),
                        "project_name": ts.get("project_name"),
                        "department": ts.get("department"),
                        "work_date": wdate,
                        "hours": float(ts.get("hours", 0.0)),
                        "billable": bool(ts.get("billable", True)),
                        "approval_status": ts.get("approval_status", "approved"),
                        "source": "synthetic_baseline",
                    }
                )

        total_hours = round(sum(item["hours"] for item in combined), 2)
        billable_hours = round(sum(item["hours"] for item in combined if item["billable"]), 2)
        non_billable_hours = round(total_hours - billable_hours, 2)
        by_project: dict[str, float] = {}
        by_department: dict[str, float] = {}
        for item in combined:
            proj_key = f"{item['project_id']} ({item['project_name']})"
            by_project[proj_key] = round(by_project.get(proj_key, 0.0) + item["hours"], 2)
            dept_key = str(item["department"])
            by_department[dept_key] = round(by_department.get(dept_key, 0.0) + item["hours"], 2)

        return {
            "session_entries_count": len(session_entries),
            "total_entries_count": len(combined),
            "total_hours": total_hours,
            "billable_hours": billable_hours,
            "non_billable_hours": non_billable_hours,
            "pending_approval_count": sum(
                1 for e in session_entries if e.approval_status == "pending_approval"
            ),
            "draft_count": sum(1 for e in session_entries if e.approval_status == "draft"),
            "hours_by_project": dict(sorted(by_project.items())),
            "hours_by_department": dict(sorted(by_department.items())),
            "is_synthetic": True,
        }
