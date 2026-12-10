"""Persistent email draft lifecycle with version-bound approval and mock delivery."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Literal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator


class EmailDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: str = Field(min_length=3, max_length=254)
    cc: list[str] = Field(default_factory=list, max_length=20)
    bcc: list[str] = Field(default_factory=list, max_length=20)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)
    tone: Literal["formal", "professional", "friendly", "concise", "persuasive", "neutral"] = "professional"
    attachments: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("recipient")
    @classmethod
    def valid_recipient(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+", value, re.I):
            raise ValueError("A valid recipient email address is required.")
        return value


class EmailDraft(EmailDraftInput):
    id: str
    owner_principal: str = "local-demo"
    status: Literal["draft_created", "awaiting_approval", "approved", "sending", "sent", "failed", "cancelled"]
    version: int = 1
    approval_hash: str | None = None
    created_at: str
    result: dict | None = None


class EmailAssistantService:
    """Transactional SQLite/Postgres draft store; provider remains mock-only."""
    def __init__(self, database_path: str | Path = ":memory:", *, database_url: str | None = None) -> None:
        self._drafts: dict[str, EmailDraft] = {}
        self._sent: list[dict] = []
        self._lock = threading.RLock()
        self._postgres = bool(database_url)
        if database_url:
            import psycopg
            from psycopg.rows import dict_row
            self._db = psycopg.connect(database_url, row_factory=dict_row, autocommit=False)
            self._db.execute("SET search_path TO email_assistant")
            if not self._db.execute("SELECT to_regclass('email_assistant.email_drafts') AS table_name").fetchone()["table_name"]:
                self._db.close()
                raise RuntimeError("Email PostgreSQL schema is not migrated; apply backend/db/email_assistant_schema.sql first.")
            self._load_existing()
            return
        path = str(database_path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS email_drafts (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL, owner_principal TEXT NOT NULL DEFAULT 'local-demo');
            CREATE TABLE IF NOT EXISTS email_draft_versions (draft_id TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(draft_id, version));
            CREATE TABLE IF NOT EXISTS email_approvals (draft_id TEXT NOT NULL, version INTEGER NOT NULL, approval_hash TEXT NOT NULL, approved_at TEXT NOT NULL, PRIMARY KEY(draft_id, version));
            CREATE TABLE IF NOT EXISTS email_deliveries (draft_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS email_audit_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, draft_id TEXT NOT NULL, action TEXT NOT NULL, version INTEGER NOT NULL, occurred_at TEXT NOT NULL, details TEXT NOT NULL, owner_principal TEXT NOT NULL DEFAULT 'local-demo', actor_principal TEXT NOT NULL DEFAULT 'local-demo');
            CREATE INDEX IF NOT EXISTS idx_email_audit_draft ON email_audit_events(draft_id, event_id);
        """)
        # Additive migration for SQLite files created before principal ownership.
        draft_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(email_drafts)")}
        if "owner_principal" not in draft_columns:
            self._db.execute("ALTER TABLE email_drafts ADD COLUMN owner_principal TEXT NOT NULL DEFAULT 'local-demo'")
        audit_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(email_audit_events)")}
        for column in ("owner_principal", "actor_principal"):
            if column not in audit_columns:
                self._db.execute(f"ALTER TABLE email_audit_events ADD COLUMN {column} TEXT NOT NULL DEFAULT 'local-demo'")
        self._load_existing()

    def _execute(self, sql: str, params: tuple = ()):
        """Execute the shared repository SQL using the selected driver's placeholders."""
        if self._postgres:
            sql = sql.replace("?", "%s")
        return self._db.execute(sql, params)

    def close(self) -> None:
        """Close the durable database connection during application shutdown."""
        with self._lock:
            self._db.close()

    def _load_existing(self) -> None:
        for row in self._db.execute("SELECT payload FROM email_drafts"):
            draft = EmailDraft.model_validate_json(row["payload"])
            self._drafts[draft.id] = draft
        for row in self._db.execute("SELECT d.draft_id, d.payload, e.owner_principal FROM email_deliveries d JOIN email_drafts e ON e.id=d.draft_id"):
            self._sent.append({"draft_id": row["draft_id"], "owner_principal": row["owner_principal"], **json.loads(row["payload"])})

    def _persist(self, draft: EmailDraft, action: str, *, actor_principal: str | None = None, new_version: bool = False, approval: bool = False, delivery: dict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        payload = draft.model_dump_json()
        with self._db:
            self._execute("INSERT INTO email_drafts(id,payload,updated_at,owner_principal) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at,owner_principal=excluded.owner_principal", (draft.id, payload, now, draft.owner_principal))
            if new_version:
                self._execute("INSERT INTO email_draft_versions(draft_id,version,payload,created_at) VALUES(?,?,?,?)", (draft.id, draft.version, payload, now))
            if approval:
                self._execute("INSERT INTO email_approvals(draft_id,version,approval_hash,approved_at) VALUES(?,?,?,?)", (draft.id, draft.version, draft.approval_hash, now))
            if delivery is not None:
                self._execute("INSERT INTO email_deliveries(draft_id,idempotency_key,payload,created_at) VALUES(?,?,?,?)", (draft.id, delivery["idempotency_key"], json.dumps(delivery), now))
            self._execute("INSERT INTO email_audit_events(draft_id,action,version,occurred_at,details,owner_principal,actor_principal) VALUES(?,?,?,?,?,?,?)", (draft.id, action, draft.version, now, json.dumps({"status": draft.status}), draft.owner_principal, actor_principal or draft.owner_principal))

    def audit(self, draft_id: str, owner_principal: str | None = None) -> list[dict]:
        with self._lock:
            self.get(draft_id, owner_principal)
            return [dict(row) for row in self._execute("SELECT action,version,occurred_at,details,owner_principal,actor_principal FROM email_audit_events WHERE draft_id=? AND owner_principal=? ORDER BY event_id", (draft_id, owner_principal or self._drafts[draft_id].owner_principal))]

    def create(self, payload: EmailDraftInput, owner_principal: str = "local-demo") -> EmailDraft:
        draft = EmailDraft(**payload.model_dump(), id="eml_" + secrets.token_urlsafe(18), owner_principal=owner_principal, status="draft_created", created_at=datetime.now(timezone.utc).isoformat())
        with self._lock:
            self._persist(draft, "created", new_version=True)
            self._drafts[draft.id] = draft
        return draft

    def get(self, draft_id: str, owner_principal: str | None = None) -> EmailDraft:
        with self._lock:
            draft = self._drafts.get(draft_id)
            if not draft or (owner_principal is not None and draft.owner_principal != owner_principal): raise KeyError(draft_id)
            return draft

    def list(self, owner_principal: str | None = None) -> list[EmailDraft]:
        with self._lock: return [d for d in self._drafts.values() if owner_principal is None or d.owner_principal == owner_principal]

    def edit(self, draft_id: str, payload: EmailDraftInput, owner_principal: str | None = None) -> EmailDraft:
        with self._lock:
            old = self.get(draft_id, owner_principal)
            if old.status in ("sending", "sent", "cancelled"): raise ValueError("This draft can no longer be edited.")
            updated = EmailDraft(**payload.model_dump(), id=old.id, owner_principal=old.owner_principal, status="draft_created", version=old.version + 1, created_at=old.created_at)
            self._persist(updated, "edited", new_version=True)
            self._drafts[draft_id] = updated
            return updated

    def approve(self, draft_id: str, owner_principal: str | None = None, actor_principal: str | None = None) -> EmailDraft:
        with self._lock:
            old = self.get(draft_id, owner_principal)
            if old.status not in ("draft_created", "awaiting_approval"): raise ValueError("Draft is not awaiting approval.")
            digest = self._digest(old)
            approved = old.model_copy(update={"status": "approved", "approval_hash": digest})
            self._persist(approved, "approved", actor_principal=actor_principal, approval=True)
            self._drafts[draft_id] = approved
            return approved

    def send(self, draft_id: str, idempotency_key: str, owner_principal: str | None = None, actor_principal: str | None = None) -> EmailDraft:
        if not idempotency_key or len(idempotency_key) > 128: raise ValueError("A valid idempotency key is required.")
        with self._lock:
            old = self.get(draft_id, owner_principal)
            if old.status == "sent": return old
            if old.status != "approved" or not old.approval_hash or old.approval_hash != self._digest(old): raise ValueError("Fresh explicit approval is required for this exact draft version.")
            sending = old.model_copy(update={"status": "sending"})
            result = {"provider": "mock", "delivered": True, "message_id": "mock_" + secrets.token_urlsafe(12), "idempotency_key": idempotency_key, "message": "Mock send completed; no real email was delivered."}
            sent = sending.model_copy(update={"status": "sent", "result": result})
            self._persist(sent, "mock_delivery", actor_principal=actor_principal, delivery=result)
            self._drafts[draft_id] = sent
            self._sent.append({"draft_id": draft_id, "owner_principal": sent.owner_principal, **result})
            return sent

    def cancel(self, draft_id: str, owner_principal: str | None = None, actor_principal: str | None = None) -> EmailDraft:
        with self._lock:
            old = self.get(draft_id, owner_principal)
            if old.status in ("sending", "sent"): raise ValueError("An email that is sending or sent cannot be cancelled.")
            updated = old.model_copy(update={"status": "cancelled", "approval_hash": None})
            self._persist(updated, "cancelled", actor_principal=actor_principal)
            self._drafts[draft_id] = updated
            return updated

    def delete(self, draft_id: str, owner_principal: str | None = None, actor_principal: str | None = None) -> None:
        with self._lock:
            if draft_id not in self._drafts or (owner_principal is not None and self._drafts[draft_id].owner_principal != owner_principal): raise KeyError(draft_id)
            if self._drafts[draft_id].status == "sent": raise ValueError("Sent email history cannot be deleted.")
            self._persist(self._drafts[draft_id], "deleted", actor_principal=actor_principal)
            with self._db: self._execute("DELETE FROM email_drafts WHERE id=?", (draft_id,))
            del self._drafts[draft_id]

    def history(self, owner_principal: str | None = None) -> list[dict]:
        with self._lock: return [entry for entry in self._sent if owner_principal is None or entry.get("owner_principal", owner_principal) == owner_principal]

    @staticmethod
    def _digest(draft: EmailDraft) -> str:
        content = draft.model_dump(exclude={"status", "approval_hash", "created_at", "result"})
        return hashlib.sha256(repr(sorted(content.items())).encode()).hexdigest()
