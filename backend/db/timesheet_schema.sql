-- Additive, application-owned timesheet persistence schema for Neon/PostgreSQL.
-- Lives in the existing email_assistant application schema so email_app_role
-- can manage session-scoped timesheet records without altering workplace tables
-- or the read-only MCP role.
BEGIN;

CREATE SCHEMA IF NOT EXISTS email_assistant;

CREATE TABLE IF NOT EXISTS email_assistant.timesheet_entries (
    id text PRIMARY KEY CHECK (id ~ '^tms_[A-Za-z0-9_-]{12,64}$'),
    payload text NOT NULL,
    updated_at timestamptz NOT NULL,
    owner_principal text NOT NULL CHECK (length(owner_principal) BETWEEN 1 AND 200)
);

CREATE TABLE IF NOT EXISTS email_assistant.timesheet_entry_versions (
    entry_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    payload text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (entry_id, version)
);

CREATE TABLE IF NOT EXISTS email_assistant.timesheet_approvals (
    entry_id text NOT NULL,
    version integer NOT NULL,
    approval_hash char(64) NOT NULL,
    decision text NOT NULL CHECK (decision IN ('approved', 'rejected', 'returned_for_correction')),
    reason text,
    decided_at timestamptz NOT NULL,
    PRIMARY KEY (entry_id, version, decision)
);

CREATE TABLE IF NOT EXISTS email_assistant.timesheet_audit_events (
    event_id bigserial PRIMARY KEY,
    entry_id text NOT NULL,
    action text NOT NULL CHECK (action IN (
        'created',
        'edited',
        'submitted',
        'resubmitted',
        'approved',
        'rejected',
        'returned_for_correction',
        'reopened',
        'deleted'
    )),
    version integer NOT NULL CHECK (version > 0),
    occurred_at timestamptz NOT NULL,
    details text NOT NULL,
    owner_principal text NOT NULL CHECK (length(owner_principal) BETWEEN 1 AND 200),
    actor_principal text NOT NULL CHECK (length(actor_principal) BETWEEN 1 AND 200)
);

CREATE INDEX IF NOT EXISTS idx_timesheet_entries_owner_updated
    ON email_assistant.timesheet_entries(owner_principal, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_timesheet_audit_owner_time
    ON email_assistant.timesheet_audit_events(owner_principal, occurred_at DESC, event_id);
CREATE INDEX IF NOT EXISTS idx_timesheet_audit_entry
    ON email_assistant.timesheet_audit_events(entry_id, event_id);

COMMIT;
