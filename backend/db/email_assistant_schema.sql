-- Additive, application-owned email persistence schema for Neon/PostgreSQL.
-- Reviewed for production: creates a dedicated namespace and new tables only.
-- It does not alter workplace tables or the read-only MCP role.
BEGIN;

CREATE SCHEMA IF NOT EXISTS email_assistant;

CREATE TABLE IF NOT EXISTS email_assistant.email_drafts (
    id text PRIMARY KEY CHECK (id ~ '^eml_[A-Za-z0-9_-]{16,64}$'),
    payload text NOT NULL,
    updated_at timestamptz NOT NULL,
    owner_principal text NOT NULL CHECK (length(owner_principal) BETWEEN 1 AND 200)
);

CREATE TABLE IF NOT EXISTS email_assistant.email_draft_versions (
    draft_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    payload text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (draft_id, version)
);

CREATE TABLE IF NOT EXISTS email_assistant.email_approvals (
    draft_id text NOT NULL,
    version integer NOT NULL,
    approval_hash char(64) NOT NULL,
    approved_at timestamptz NOT NULL,
    PRIMARY KEY (draft_id, version)
);

CREATE TABLE IF NOT EXISTS email_assistant.email_deliveries (
    draft_id text PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    payload text NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS email_assistant.email_audit_events (
    event_id bigserial PRIMARY KEY,
    draft_id text NOT NULL,
    action text NOT NULL CHECK (action IN ('created','edited','approved','cancelled','deleted','mock_delivery','delivery_failed')),
    version integer NOT NULL CHECK (version > 0),
    occurred_at timestamptz NOT NULL,
    details text NOT NULL,
    owner_principal text NOT NULL CHECK (length(owner_principal) BETWEEN 1 AND 200),
    actor_principal text NOT NULL CHECK (length(actor_principal) BETWEEN 1 AND 200)
);

CREATE INDEX IF NOT EXISTS idx_email_drafts_owner_updated
    ON email_assistant.email_drafts(owner_principal, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_email_audit_owner_time
    ON email_assistant.email_audit_events(owner_principal, occurred_at DESC, event_id);
CREATE INDEX IF NOT EXISTS idx_email_audit_draft
    ON email_assistant.email_audit_events(draft_id, event_id);

COMMIT;
