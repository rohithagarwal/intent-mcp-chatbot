-- Phase 5 Stage 5B: Synthetic Enterprise Demo Schema & Seed Data for Neon PostgreSQL
-- Executed ONLY by scripts/provision_neon_db.py using elevated provisioning credentials.
-- All records are strictly synthetic demonstration data marked with is_synthetic = TRUE.

CREATE TABLE IF NOT EXISTS departments (
    department_name TEXT PRIMARY KEY,
    head TEXT NOT NULL,
    employee_count INTEGER NOT NULL CHECK (employee_count >= 0),
    active_projects_count INTEGER NOT NULL CHECK (active_projects_count >= 0),
    is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)
);

CREATE TABLE IF NOT EXISTS employees (
    employee_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    department TEXT NOT NULL REFERENCES departments(department_name),
    email TEXT NOT NULL UNIQUE,
    is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    project_name TEXT NOT NULL UNIQUE,
    owner_employee TEXT NOT NULL,
    owner_employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'completed', 'on_hold', 'delayed', 'cancelled')),
    department TEXT NOT NULL REFERENCES departments(department_name),
    deadline TEXT NOT NULL,
    is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    project_name TEXT NOT NULL REFERENCES projects(project_name),
    assignee TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'in_progress', 'completed', 'blocked')),
    is_synthetic BOOLEAN NOT NULL DEFAULT TRUE CHECK (is_synthetic = TRUE)
);

CREATE INDEX IF NOT EXISTS idx_employees_name_lower ON employees (LOWER(name));
CREATE INDEX IF NOT EXISTS idx_projects_status_lower ON projects (LOWER(status));
CREATE INDEX IF NOT EXISTS idx_projects_department_lower ON projects (LOWER(department));
CREATE INDEX IF NOT EXISTS idx_tasks_status_lower ON tasks (LOWER(status));

INSERT INTO departments (department_name, head, employee_count, active_projects_count, is_synthetic)
VALUES
    ('AI Engineering', 'Rohit Sharma', 12, 2, TRUE),
    ('Platform Engineering', 'John Carter', 15, 1, TRUE),
    ('Enterprise Operations', 'Ananya Rao', 9, 1, TRUE)
ON CONFLICT (department_name) DO UPDATE SET
    head = EXCLUDED.head,
    employee_count = EXCLUDED.employee_count,
    active_projects_count = EXCLUDED.active_projects_count,
    is_synthetic = EXCLUDED.is_synthetic;

INSERT INTO employees (employee_id, name, role, department, email, is_synthetic)
VALUES
    ('EMP-101', 'Rohit Sharma', 'Senior AI Engineer', 'AI Engineering', 'rohit.sharma@synthetic-demo.local', TRUE),
    ('EMP-102', 'John Carter', 'Backend Lead', 'Platform Engineering', 'john.carter@synthetic-demo.local', TRUE),
    ('EMP-103', 'Ananya Rao', 'Product Analyst', 'Enterprise Operations', 'ananya.rao@synthetic-demo.local', TRUE)
ON CONFLICT (employee_id) DO UPDATE SET
    name = EXCLUDED.name,
    role = EXCLUDED.role,
    department = EXCLUDED.department,
    email = EXCLUDED.email,
    is_synthetic = EXCLUDED.is_synthetic;

INSERT INTO projects (project_id, project_name, owner_employee, owner_employee_id, status, department, deadline, is_synthetic)
VALUES
    ('PRJ-201', 'MCP Gateway Rollout', 'Rohit Sharma', 'EMP-101', 'pending', 'AI Engineering', '2027-01-15', TRUE),
    ('PRJ-202', 'Guardrails Audit Pipeline', 'Rohit Sharma', 'EMP-101', 'active', 'AI Engineering', '2026-12-28', TRUE),
    ('PRJ-203', 'Neon Schema Migration', 'John Carter', 'EMP-102', 'pending', 'Platform Engineering', '2027-01-30', TRUE),
    ('PRJ-204', 'CRM Sync Connector', 'Ananya Rao', 'EMP-103', 'completed', 'Enterprise Operations', '2026-11-20', TRUE)
ON CONFLICT (project_id) DO UPDATE SET
    project_name = EXCLUDED.project_name,
    owner_employee = EXCLUDED.owner_employee,
    owner_employee_id = EXCLUDED.owner_employee_id,
    status = EXCLUDED.status,
    department = EXCLUDED.department,
    deadline = EXCLUDED.deadline,
    is_synthetic = EXCLUDED.is_synthetic;

INSERT INTO tasks (task_id, title, project_name, assignee, status, is_synthetic)
VALUES
    ('TSK-301', 'Define MCP tool allowlist schema', 'MCP Gateway Rollout', 'Rohit Sharma', 'pending', TRUE),
    ('TSK-302', 'Implement prompt injection filter tests', 'Guardrails Audit Pipeline', 'Rohit Sharma', 'in_progress', TRUE),
    ('TSK-303', 'Provision Neon staging branch', 'Neon Schema Migration', 'John Carter', 'pending', TRUE)
ON CONFLICT (task_id) DO UPDATE SET
    title = EXCLUDED.title,
    project_name = EXCLUDED.project_name,
    assignee = EXCLUDED.assignee,
    status = EXCLUDED.status,
    is_synthetic = EXCLUDED.is_synthetic;
