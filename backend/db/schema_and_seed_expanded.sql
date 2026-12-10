-- Comprehensive Synthetic Workplace Schema (Phase 1 Report & Future Phases)
-- Keeps read-only runtime role `intent_readonly` strictly enforced.

CREATE TABLE IF NOT EXISTS project_assignments (
    assignment_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    project_name TEXT NOT NULL,
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    employee_name TEXT NOT NULL,
    role_on_project TEXT NOT NULL,
    allocation_pct INTEGER NOT NULL CHECK (allocation_pct BETWEEN 1 AND 100),
    is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)
);

CREATE TABLE IF NOT EXISTS timesheets (
    timesheet_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    employee_name TEXT NOT NULL,
    department TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    project_name TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(task_id),
    work_date DATE NOT NULL,
    hours NUMERIC(5,2) NOT NULL CHECK (hours > 0 AND hours <= 45),
    billable BOOLEAN NOT NULL DEFAULT TRUE,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('daily', 'weekly')),
    approval_status TEXT NOT NULL CHECK (approval_status IN ('approved', 'submitted', 'draft')),
    notes TEXT NOT NULL DEFAULT '',
    is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)
);
