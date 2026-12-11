import { z } from "zod";
import { requestJson, type ApiRequestOptions } from "./client";
import {
  TimesheetEntrySchema,
  TimesheetSummarySchema,
  type TimesheetEntry,
} from "../schemas/apiSchemas";

const EmptySchema = z.null();
const TimesheetListSchema = z.array(TimesheetEntrySchema);
const TimesheetAuditListSchema = z.array(
  z.object({
    entry_id: z.string(),
    action: z.string(),
    version: z.number(),
    details: z.string(),
    occurred_at: z.string(),
  }),
);

export type TimesheetAuditRecord = z.infer<typeof TimesheetAuditListSchema>[number];

export interface TimesheetCreateOrUpdateInput {
  project_id: string;
  project_name: string;
  task_id?: string | null;
  employee_id?: string;
  employee_name?: string;
  department?: string;
  work_date: string;
  start_time?: string | null;
  end_time?: string | null;
  break_minutes?: number;
  hours?: number | null;
  billable?: boolean;
  entry_type?: "daily" | "weekly";
  description: string;
  manager_id?: string | null;
  manager_name?: string | null;
}

export async function listTimesheets(
  params: {
    project_id?: string;
    department?: string;
    approval_status?: string;
    start_date?: string;
    end_date?: string;
    billable?: boolean;
  } = {},
  options: ApiRequestOptions = {},
) {
  const qs = new URLSearchParams();
  if (params.project_id) qs.set("project_id", params.project_id);
  if (params.department) qs.set("department", params.department);
  if (params.approval_status) qs.set("approval_status", params.approval_status);
  if (params.start_date) qs.set("start_date", params.start_date);
  if (params.end_date) qs.set("end_date", params.end_date);
  if (typeof params.billable === "boolean") qs.set("billable", String(params.billable));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return requestJson(`/api/v1/timesheets${suffix}`, TimesheetListSchema, {
    ...options,
    method: "GET",
  });
}

export async function getTimesheetSummary(options: ApiRequestOptions = {}) {
  return requestJson("/api/v1/timesheets/summary", TimesheetSummarySchema, {
    ...options,
    method: "GET",
  });
}

export async function createTimesheet(
  body: TimesheetCreateOrUpdateInput,
  options: ApiRequestOptions = {},
) {
  return requestJson("/api/v1/timesheets", TimesheetEntrySchema, {
    ...options,
    method: "POST",
    body,
  });
}

export async function updateTimesheet(
  id: string,
  body: TimesheetCreateOrUpdateInput,
  options: ApiRequestOptions = {},
) {
  return requestJson(`/api/v1/timesheets/${encodeURIComponent(id)}`, TimesheetEntrySchema, {
    ...options,
    method: "PUT",
    body,
  });
}

export async function deleteTimesheet(id: string, options: ApiRequestOptions = {}) {
  return requestJson(`/api/v1/timesheets/${encodeURIComponent(id)}`, EmptySchema, {
    ...options,
    method: "DELETE",
  });
}

export async function submitTimesheets(
  entryIds: string[],
  options: ApiRequestOptions = {},
) {
  return requestJson("/api/v1/timesheets/submit", TimesheetListSchema, {
    ...options,
    method: "POST",
    body: {
      entry_ids: entryIds,
      idempotency_key: crypto.randomUUID(),
    },
  });
}

export async function approveTimesheet(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/timesheets/${encodeURIComponent(id)}/approve`,
    TimesheetEntrySchema,
    { ...options, method: "POST", body: {} },
  );
}

export async function rejectTimesheet(
  id: string,
  reason: string,
  options: ApiRequestOptions = {},
) {
  return requestJson(
    `/api/v1/timesheets/${encodeURIComponent(id)}/reject`,
    TimesheetEntrySchema,
    { ...options, method: "POST", body: { reason: reason || "Rejected in demo review." } },
  );
}

export async function returnTimesheet(
  id: string,
  reason: string,
  options: ApiRequestOptions = {},
) {
  return requestJson(
    `/api/v1/timesheets/${encodeURIComponent(id)}/return`,
    TimesheetEntrySchema,
    { ...options, method: "POST", body: { reason: reason || "Returned for correction." } },
  );
}

export async function reopenTimesheet(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/timesheets/${encodeURIComponent(id)}/reopen`,
    TimesheetEntrySchema,
    { ...options, method: "POST", body: {} },
  );
}

export async function getTimesheetVersions(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/timesheets/${encodeURIComponent(id)}/versions`,
    TimesheetListSchema,
    { ...options, method: "GET" },
  );
}

export async function getTimesheetAudit(id: string, options: ApiRequestOptions = {}) {
  return requestJson(
    `/api/v1/timesheets/${encodeURIComponent(id)}/audit`,
    TimesheetAuditListSchema,
    { ...options, method: "GET" },
  );
}

export function buildUpdateInputFromEntry(
  entry: TimesheetEntry,
  overrides: Partial<TimesheetCreateOrUpdateInput> = {},
): TimesheetCreateOrUpdateInput {
  return {
    project_id: entry.project_id,
    project_name: entry.project_name,
    task_id: entry.task_id ?? null,
    employee_id: entry.employee_id,
    employee_name: entry.employee_name,
    department: entry.department,
    work_date: entry.work_date,
    start_time: entry.start_time ?? null,
    end_time: entry.end_time ?? null,
    break_minutes: entry.break_minutes,
    hours: entry.hours,
    billable: entry.billable,
    entry_type: entry.entry_type,
    description: entry.description,
    manager_id: entry.manager_id ?? null,
    manager_name: entry.manager_name ?? null,
    ...overrides,
  };
}
