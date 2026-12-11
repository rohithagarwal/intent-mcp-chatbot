import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { TimesheetCard } from "../components/TimesheetCard";
import type { TimesheetEntry, TimesheetSkillResult } from "../schemas/apiSchemas";

const sampleEntry: TimesheetEntry = {
  id: "ts_demo_001",
  employee_id: "EMP-101",
  employee_name: "Rohit Sharma",
  department: "AI Engineering",
  project_id: "PRJ-201",
  project_name: "MCP Gateway Rollout",
  task_id: "TSK-390",
  work_date: "2026-12-10",
  start_time: "09:00",
  end_time: "17:30",
  break_minutes: 30,
  hours: 8,
  billable: true,
  entry_type: "daily",
  description: "Built gateway routing middleware",
  submission_status: "draft",
  approval_status: "draft",
  manager_id: "EMP-100",
  manager_name: "Asha Rao",
  version: 1,
  approval_hash: null,
  rejection_reason: null,
  submission_idempotency_key: null,
  created_at: "2026-12-10T10:00:00Z",
  updated_at: "2026-12-10T10:00:00Z",
  is_synthetic: true,
  simulated_approval: true,
};

const sampleResult: TimesheetSkillResult = {
  operation: "log_timesheet",
  entry: sampleEntry,
  entries: [sampleEntry],
  summary: {
    session_entries_count: 1,
    total_entries_count: 721,
    total_hours: 8,
    billable_hours: 8,
    non_billable_hours: 0,
    pending_approval_count: 0,
    draft_count: 1,
    hours_by_project: { "PRJ-201 (MCP Gateway Rollout)": 8 },
    hours_by_department: { "AI Engineering": 8 },
    is_synthetic: true,
  },
  is_synthetic: true,
};

describe("TimesheetCard", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("renders summary strip, synthetic badges, and supports edit + submit + simulated approve", async () => {
    const user = userEvent.setup();
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/timesheets/ts_demo_001") && init?.method === "PUT") {
        return new Response(
          JSON.stringify({ ...sampleEntry, hours: 7.5, version: 2, description: "Updated description" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/v1/timesheets/submit") && init?.method === "POST") {
        return new Response(
          JSON.stringify([
            {
              ...sampleEntry,
              hours: 7.5,
              version: 2,
              submission_status: "submitted",
              approval_status: "pending_approval",
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/api/v1/timesheets/ts_demo_001/approve") && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            ...sampleEntry,
            hours: 7.5,
            version: 2,
            submission_status: "submitted",
            approval_status: "approved",
            approval_hash: "abc123def4567890",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
    });

    render(<TimesheetCard result={sampleResult} />);

    expect(screen.getByText(/MCP Gateway Rollout \(PRJ-201\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Simulated Demo/i)).toBeInTheDocument();
    expect(screen.getAllByText("8.0h").length).toBeGreaterThanOrEqual(1);

    await user.click(screen.getByRole("button", { name: /^Edit$/i }));
    const hoursField = screen.getByLabelText(/Hours/i);
    await user.clear(hoursField);
    await user.type(hoursField, "7.5");
    await user.click(screen.getByRole("button", { name: /Save Changes/i }));

    await waitFor(() => {
      expect(screen.getByText("v2")).toBeInTheDocument();
    });

    await user.click(screen.getByRole("button", { name: /^Submit$/i }));
    await waitFor(() => {
      expect(screen.getByText(/pending approval/i)).toBeInTheDocument();
    });

    await user.click(screen.getByRole("button", { name: /Simulate Approve/i }));
    await waitFor(() => {
      expect(screen.getByText(/^approved$/i)).toBeInTheDocument();
    });

    expect(fetchSpy).toHaveBeenCalled();
  });
});
