import { useState } from "react";
import type {
  TimesheetEntry,
  TimesheetSkillResult,
  TimesheetSummary,
} from "../schemas/apiSchemas";
import {
  approveTimesheet,
  buildUpdateInputFromEntry,
  deleteTimesheet,
  getTimesheetAudit,
  getTimesheetVersions,
  rejectTimesheet,
  reopenTimesheet,
  returnTimesheet,
  submitTimesheets,
  updateTimesheet,
  type TimesheetAuditRecord,
} from "../api/timesheetApi";

function statusToneClass(status: TimesheetEntry["approval_status"]): string {
  switch (status) {
    case "approved":
      return "pill--success";
    case "pending_approval":
      return "pill--accent";
    case "rejected":
      return "pill--danger";
    case "returned_for_correction":
      return "pill--warn";
    default:
      return "pill--neutral";
  }
}

export function TimesheetEntryItem({
  initialEntry,
  onChanged,
}: {
  initialEntry: TimesheetEntry;
  onChanged?: () => void;
}) {
  const [entry, setEntry] = useState(initialEntry);
  const [editing, setEditing] = useState(false);
  const [deleted, setDeleted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [hoursInput, setHoursInput] = useState(String(initialEntry.hours));
  const [workDateInput, setWorkDateInput] = useState(initialEntry.work_date);
  const [startTimeInput, setStartTimeInput] = useState(initialEntry.start_time ?? "");
  const [endTimeInput, setEndTimeInput] = useState(initialEntry.end_time ?? "");
  const [breakInput, setBreakInput] = useState(String(initialEntry.break_minutes ?? 0));
  const [billableInput, setBillableInput] = useState(initialEntry.billable);
  const [descriptionInput, setDescriptionInput] = useState(initialEntry.description);
  const [decisionReason, setDecisionReason] = useState("");
  const [reasonMode, setReasonMode] = useState<"reject" | "return" | null>(null);

  const [historyOpen, setHistoryOpen] = useState(false);
  const [versions, setVersions] = useState<TimesheetEntry[] | null>(null);
  const [auditEvents, setAuditEvents] = useState<TimesheetAuditRecord[] | null>(null);

  const syncForm = (next: TimesheetEntry) => {
    setHoursInput(String(next.hours));
    setWorkDateInput(next.work_date);
    setStartTimeInput(next.start_time ?? "");
    setEndTimeInput(next.end_time ?? "");
    setBreakInput(String(next.break_minutes ?? 0));
    setBillableInput(next.billable);
    setDescriptionInput(next.description);
  };

  const runAction = async (
    action: () => Promise<{ data: TimesheetEntry }>,
    successMessage?: string,
  ) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await action();
      setEntry(res.data);
      syncForm(res.data);
      if (successMessage) setNotice(successMessage);
      onChanged?.();
      return res.data;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Timesheet action failed.");
      return null;
    } finally {
      setBusy(false);
    }
  };

  const handleSave = async () => {
    const parsedHours = Number(hoursInput);
    const parsedBreak = Number(breakInput || "0");
    if (!startTimeInput && (!Number.isFinite(parsedHours) || parsedHours <= 0)) {
      setError("Enter valid working hours greater than 0.");
      return;
    }
    const payload = buildUpdateInputFromEntry(entry, {
      work_date: workDateInput.trim(),
      start_time: startTimeInput.trim() || null,
      end_time: endTimeInput.trim() || null,
      break_minutes: Number.isFinite(parsedBreak) ? Math.max(0, Math.round(parsedBreak)) : 0,
      hours: startTimeInput.trim() && endTimeInput.trim() ? null : parsedHours,
      billable: billableInput,
      description: descriptionInput.trim() || entry.description,
    });
    const updated = await runAction(
      () => updateTimesheet(entry.id, payload),
      "Timesheet entry updated.",
    );
    if (updated) {
      setEditing(false);
    }
  };

  const handleSubmit = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await submitTimesheets([entry.id]);
      const updated = res.data[0];
      if (updated) {
        setEntry(updated);
        syncForm(updated);
      }
      setNotice("Timesheet submitted for simulated manager approval.");
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to submit timesheet.");
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    setBusy(true);
    setError(null);
    try {
      await deleteTimesheet(entry.id);
      setDeleted(true);
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete timesheet.");
    } finally {
      setBusy(false);
    }
  };

  const toggleHistory = async () => {
    const next = !historyOpen;
    setHistoryOpen(next);
    if (!next) return;
    try {
      const [verRes, audRes] = await Promise.all([
        getTimesheetVersions(entry.id),
        getTimesheetAudit(entry.id),
      ]);
      setVersions(verRes.data);
      setAuditEvents(audRes.data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load timesheet history.");
    }
  };

  if (deleted) {
    return (
      <div className="timesheet-card timesheet-card--deleted">
        <p className="header-subtitle">Timesheet entry {entry.id} deleted.</p>
      </div>
    );
  }

  const canEdit =
    entry.approval_status === "draft" ||
    entry.approval_status === "returned_for_correction" ||
    entry.approval_status === "rejected";
  const canSubmit = canEdit;
  const canApproveOrDecide = entry.approval_status === "pending_approval";
  const canReopen =
    entry.approval_status === "approved" ||
    entry.approval_status === "rejected" ||
    entry.approval_status === "returned_for_correction";

  return (
    <section className="timesheet-card" aria-label={`Timesheet ${entry.id}`}>
      <div className="timesheet-card__header">
        <div>
          <strong className="timesheet-card__title">
            {entry.project_name} ({entry.project_id})
          </strong>
          <div className="timesheet-card__meta">
            <span>{entry.employee_name}</span>
            <span>·</span>
            <span>{entry.department}</span>
            <span>·</span>
            <span>{entry.work_date}</span>
            <span>·</span>
            <span>{entry.hours.toFixed(2)}h</span>
            {entry.start_time && entry.end_time ? (
              <span>
                ({entry.start_time}–{entry.end_time}
                {entry.break_minutes > 0 ? `, ${entry.break_minutes}m break` : ""})
              </span>
            ) : null}
          </div>
        </div>
        <div className="timesheet-card__badges">
          <span className={`pill ${entry.billable ? "pill--accent" : "pill--neutral"}`}>
            {entry.billable ? "Billable" : "Non-billable"}
          </span>
          <span className={`pill ${statusToneClass(entry.approval_status)}`}>
            {entry.approval_status.replace(/_/g, " ")}
          </span>
          <span className="pill pill--neutral">v{entry.version}</span>
          <span className="pill pill--neutral" title="Demo-only simulated manager approval">
            Simulated Demo
          </span>
        </div>
      </div>

      {!editing ? (
        <div className="timesheet-card__body">
          <p>{entry.description}</p>
          {entry.manager_name ? (
            <p className="timesheet-card__submeta">
              Approving Manager: {entry.manager_name}
              {entry.task_id ? ` · Task: ${entry.task_id}` : ""}
              {entry.approval_hash ? ` · Hash: ${entry.approval_hash.slice(0, 12)}…` : ""}
            </p>
          ) : null}
          {entry.rejection_reason ? (
            <p className="timesheet-card__reason" role="status">
              Manager note: {entry.rejection_reason}
            </p>
          ) : null}
        </div>
      ) : (
        <div className="timesheet-edit-form">
          <label className="timesheet-field">
            <span>Work Date</span>
            <input
              type="date"
              value={workDateInput}
              onChange={(e) => setWorkDateInput(e.target.value)}
            />
          </label>
          <label className="timesheet-field">
            <span>Hours</span>
            <input
              type="number"
              step="0.25"
              min="0.25"
              max="16"
              value={hoursInput}
              onChange={(e) => setHoursInput(e.target.value)}
            />
          </label>
          <label className="timesheet-field">
            <span>Start Time</span>
            <input
              type="time"
              value={startTimeInput}
              onChange={(e) => setStartTimeInput(e.target.value)}
            />
          </label>
          <label className="timesheet-field">
            <span>End Time</span>
            <input
              type="time"
              value={endTimeInput}
              onChange={(e) => setEndTimeInput(e.target.value)}
            />
          </label>
          <label className="timesheet-field">
            <span>Break (min)</span>
            <input
              type="number"
              min="0"
              max="480"
              value={breakInput}
              onChange={(e) => setBreakInput(e.target.value)}
            />
          </label>
          <label className="timesheet-field timesheet-field--checkbox">
            <input
              type="checkbox"
              checked={billableInput}
              onChange={(e) => setBillableInput(e.target.checked)}
            />
            <span>Billable</span>
          </label>
          <label className="timesheet-field timesheet-field--full">
            <span>Description</span>
            <textarea
              rows={2}
              value={descriptionInput}
              onChange={(e) => setDescriptionInput(e.target.value)}
            />
          </label>
          <div className="timesheet-card__actions">
            <button type="button" className="btn btn--sm btn--primary" disabled={busy} onClick={() => void handleSave()}>
              Save Changes
            </button>
            <button type="button" className="btn btn--sm btn--ghost" disabled={busy} onClick={() => setEditing(false)}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {reasonMode ? (
        <div className="timesheet-reason-box">
          <input
            type="text"
            placeholder={reasonMode === "reject" ? "Reason for rejection…" : "Correction needed…"}
            value={decisionReason}
            onChange={(e) => setDecisionReason(e.target.value)}
          />
          <button
            type="button"
            className="btn btn--sm btn--primary"
            disabled={busy}
            onClick={() => {
              const fn = reasonMode === "reject" ? rejectTimesheet : returnTimesheet;
              const msg =
                reasonMode === "reject"
                  ? "Timesheet rejected (simulated)."
                  : "Timesheet returned for correction (simulated).";
              void runAction(() => fn(entry.id, decisionReason), msg).then((ok) => {
                if (ok) {
                  setReasonMode(null);
                  setDecisionReason("");
                }
              });
            }}
          >
            Confirm {reasonMode === "reject" ? "Reject" : "Return"}
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={busy}
            onClick={() => setReasonMode(null)}
          >
            Cancel
          </button>
        </div>
      ) : null}

      {error ? (
        <p className="auth-error" role="alert">
          {error}
        </p>
      ) : null}
      {notice ? (
        <p className="timesheet-notice" role="status">
          {notice}
        </p>
      ) : null}

      <div className="timesheet-card__actions">
        {canEdit && !editing ? (
          <button type="button" className="btn btn--sm btn--ghost" disabled={busy} onClick={() => setEditing(true)}>
            Edit
          </button>
        ) : null}
        {canSubmit ? (
          <button type="button" className="btn btn--sm btn--primary" disabled={busy} onClick={() => void handleSubmit()}>
            Submit
          </button>
        ) : null}
        {canApproveOrDecide ? (
          <>
            <button
              type="button"
              className="btn btn--sm btn--primary"
              disabled={busy}
              onClick={() =>
                void runAction(() => approveTimesheet(entry.id), "Timesheet approved (simulated).")
              }
            >
              Simulate Approve
            </button>
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              disabled={busy}
              onClick={() => setReasonMode("return")}
            >
              Return
            </button>
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              disabled={busy}
              onClick={() => setReasonMode("reject")}
            >
              Reject
            </button>
          </>
        ) : null}
        {canReopen ? (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={busy}
            onClick={() =>
              void runAction(() => reopenTimesheet(entry.id), "Timesheet reopened to draft.")
            }
          >
            Reopen
          </button>
        ) : null}
        {canEdit ? (
          <button type="button" className="btn btn--sm btn--ghost" disabled={busy} onClick={() => void handleDelete()}>
            Delete
          </button>
        ) : null}
        <button type="button" className="btn btn--sm btn--ghost" disabled={busy} onClick={() => void toggleHistory()}>
          {historyOpen ? "Hide History" : "Versions & Audit"}
        </button>
      </div>

      {historyOpen ? (
        <div className="timesheet-history">
          {versions ? (
            <div>
              <strong>Versions ({versions.length})</strong>
              <ul className="timesheet-history-list">
                {versions.map((v) => (
                  <li key={`${v.id}-v${v.version}`}>
                    v{v.version} · {v.work_date} · {v.hours}h · {v.approval_status} — {v.description}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {auditEvents ? (
            <div>
              <strong>Audit Log ({auditEvents.length})</strong>
              <ul className="timesheet-history-list">
                {auditEvents.map((ev, idx) => (
                  <li key={`${ev.entry_id}-${ev.action}-${idx}`}>
                    {ev.action} (v{ev.version}) — {ev.details}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

export function TimesheetSummaryStrip({ summary }: { summary: TimesheetSummary }) {
  return (
    <div className="timesheet-summary-strip" aria-label="Timesheet summary">
      <div className="timesheet-stat">
        <span className="timesheet-stat__label">Total Hours</span>
        <strong className="timesheet-stat__value">{summary.total_hours.toFixed(1)}h</strong>
      </div>
      <div className="timesheet-stat">
        <span className="timesheet-stat__label">Billable</span>
        <strong className="timesheet-stat__value">{summary.billable_hours.toFixed(1)}h</strong>
      </div>
      <div className="timesheet-stat">
        <span className="timesheet-stat__label">Non-Billable</span>
        <strong className="timesheet-stat__value">{summary.non_billable_hours.toFixed(1)}h</strong>
      </div>
      <div className="timesheet-stat">
        <span className="timesheet-stat__label">Session Entries</span>
        <strong className="timesheet-stat__value">{summary.session_entries_count}</strong>
      </div>
    </div>
  );
}

export function TimesheetCard({
  result,
  onChanged,
}: {
  result: TimesheetSkillResult;
  onChanged?: () => void;
}) {
  const entries = result.entries.length > 0 ? result.entries : result.entry ? [result.entry] : [];

  return (
    <div className="timesheet-panel" aria-label="Timesheet results">
      <div className="timesheet-panel__header">
        <strong>Timesheet Management</strong>
        <span className="pill pill--neutral">Synthetic Demo · Session-Scoped</span>
      </div>
      {result.summary ? <TimesheetSummaryStrip summary={result.summary} /> : null}
      {entries.map((entry) => (
        <TimesheetEntryItem
          key={`${entry.id}-v${entry.version}-${entry.approval_status}`}
          initialEntry={entry}
          onChanged={onChanged}
        />
      ))}
    </div>
  );
}
