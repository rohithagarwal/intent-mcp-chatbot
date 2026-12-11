"""Persistent email draft lifecycle with version-bound approval and mock delivery."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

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

    def __init__(
        self,
        database_path: str | Path = ":memory:",
        *,
        database_url: str | None = None,
        pool: Any = None,
    ) -> None:
        self._lock = threading.RLock()
        self._postgres = bool(database_url or pool is not None)
        self._pool = pool
        self._db: sqlite3.Connection | None = None

        if self._postgres:
            if self._pool is None:
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool

                def _configure_conn(conn: Any) -> None:
                    conn.execute("SET search_path TO email_assistant")
                    conn.commit()

                self._pool = ConnectionPool(
                    conninfo=database_url,
                    min_size=1,
                    max_size=5,
                    timeout=10.0,
                    kwargs={"row_factory": dict_row, "autocommit": False},
                    configure=_configure_conn,
                    check=ConnectionPool.check_connection,
                    open=True,
                )
            with self._pool.connection() as conn:
                with conn.transaction():
                    conn.execute("SET search_path TO email_assistant")
                    row = conn.execute("SELECT to_regclass('email_assistant.email_drafts') AS table_name").fetchone()
                    table_name = row["table_name"] if isinstance(row, dict) else (row[0] if row else None)
                    if not table_name:
                        raise RuntimeError(
                            "Email PostgreSQL schema is not migrated; apply backend/db/email_assistant_schema.sql first."
                        )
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
        draft_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(email_drafts)")}
        if "owner_principal" not in draft_columns:
            self._db.execute("ALTER TABLE email_drafts ADD COLUMN owner_principal TEXT NOT NULL DEFAULT 'local-demo'")
        audit_columns = {row["name"] for row in self._db.execute("PRAGMA table_info(email_audit_events)")}
        for column in ("owner_principal", "actor_principal"):
            if column not in audit_columns:
                self._db.execute(f"ALTER TABLE email_audit_events ADD COLUMN {column} TEXT NOT NULL DEFAULT 'local-demo'")

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        """Provide an isolated transactional query executor for PostgreSQL or SQLite."""
        if self._postgres:
            assert self._pool is not None
            with self._pool.connection() as conn:
                with conn.transaction():
                    conn.execute("SET search_path TO email_assistant")

                    def _pg_exec(sql: str, params: tuple = ()) -> Any:
                        return conn.execute(sql.replace("?", "%s"), params)

                    yield _pg_exec
            return

        assert self._db is not None
        with self._lock:
            with self._db:
                def _sqlite_exec(sql: str, params: tuple = ()) -> Any:
                    return self._db.execute(sql, params)  # type: ignore[union-attr]

                yield _sqlite_exec

    def close(self) -> None:
        """Close the durable database connection or pool during application shutdown."""
        if self._postgres:
            if self._pool is not None:
                self._pool.close()
            return
        with self._lock:
            if self._db is not None:
                self._db.close()

    def _row_to_draft(self, row: Any) -> EmailDraft:
        payload = row["payload"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]
        return EmailDraft.model_validate_json(payload)

    def _get_locked(self, exec_fn: Any, draft_id: str, owner_principal: str | None = None) -> EmailDraft:
        if owner_principal is None:
            row = exec_fn("SELECT payload FROM email_drafts WHERE id=?", (draft_id,)).fetchone()
        else:
            row = exec_fn(
                "SELECT payload FROM email_drafts WHERE id=? AND owner_principal=?",
                (draft_id, owner_principal),
            ).fetchone()
        if row is None:
            raise KeyError(draft_id)
        return self._row_to_draft(row)

    def _persist_in_tx(
        self,
        exec_fn: Any,
        draft: EmailDraft,
        action: str,
        *,
        actor_principal: str | None = None,
        new_version: bool = False,
        approval: bool = False,
        delivery: dict | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        payload = draft.model_dump_json()
        exec_fn(
            "INSERT INTO email_drafts(id,payload,updated_at,owner_principal) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at,owner_principal=excluded.owner_principal",
            (draft.id, payload, now, draft.owner_principal),
        )
        if new_version:
            exec_fn(
                "INSERT INTO email_draft_versions(draft_id,version,payload,created_at) VALUES(?,?,?,?)",
                (draft.id, draft.version, payload, now),
            )
        if approval:
            exec_fn(
                "INSERT INTO email_approvals(draft_id,version,approval_hash,approved_at) VALUES(?,?,?,?)",
                (draft.id, draft.version, draft.approval_hash, now),
            )
        if delivery is not None:
            exec_fn(
                "INSERT INTO email_deliveries(draft_id,idempotency_key,payload,created_at) VALUES(?,?,?,?)",
                (draft.id, delivery["idempotency_key"], json.dumps(delivery), now),
            )
        exec_fn(
            "INSERT INTO email_audit_events(draft_id,action,version,occurred_at,details,owner_principal,actor_principal) VALUES(?,?,?,?,?,?,?)",
            (draft.id, action, draft.version, now, json.dumps({"status": draft.status}), draft.owner_principal, actor_principal or draft.owner_principal),
        )

    def audit(self, draft_id: str, owner_principal: str | None = None) -> list[dict]:
        with self._tx() as exec_fn:
            draft = self._get_locked(exec_fn, draft_id, owner_principal)
            rows = exec_fn(
                "SELECT action,version,occurred_at,details,owner_principal,actor_principal "
                "FROM email_audit_events WHERE draft_id=? AND owner_principal=? ORDER BY event_id",
                (draft_id, owner_principal or draft.owner_principal),
            ).fetchall()
            results: list[dict] = []
            for row in rows:
                item = dict(row)
                occ = item.get("occurred_at")
                if hasattr(occ, "isoformat"):
                    item["occurred_at"] = occ.isoformat()
                results.append(item)
            return results

    def versions(self, draft_id: str, owner_principal: str | None = None) -> list[EmailDraft]:
        with self._tx() as exec_fn:
            self._get_locked(exec_fn, draft_id, owner_principal)
            rows = exec_fn(
                "SELECT payload FROM email_draft_versions WHERE draft_id=? ORDER BY version ASC",
                (draft_id,),
            ).fetchall()
            return [self._row_to_draft(row) for row in rows]

    def create(self, payload: EmailDraftInput, owner_principal: str = "local-demo") -> EmailDraft:
        draft = EmailDraft(
            **payload.model_dump(),
            id="eml_" + secrets.token_urlsafe(18),
            owner_principal=owner_principal,
            status="draft_created",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._tx() as exec_fn:
            self._persist_in_tx(exec_fn, draft, "created", new_version=True)
        return draft

    def get(self, draft_id: str, owner_principal: str | None = None) -> EmailDraft:
        with self._tx() as exec_fn:
            return self._get_locked(exec_fn, draft_id, owner_principal)

    def list(self, owner_principal: str | None = None) -> list[EmailDraft]:
        with self._tx() as exec_fn:
            if owner_principal is None:
                rows = exec_fn("SELECT payload FROM email_drafts ORDER BY updated_at DESC").fetchall()
            else:
                rows = exec_fn(
                    "SELECT payload FROM email_drafts WHERE owner_principal=? ORDER BY updated_at DESC",
                    (owner_principal,),
                ).fetchall()
            return [self._row_to_draft(row) for row in rows]

    def edit(self, draft_id: str, payload: EmailDraftInput, owner_principal: str | None = None) -> EmailDraft:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, draft_id, owner_principal)
            if old.status in ("sending", "sent", "cancelled"):
                raise ValueError("This draft can no longer be edited.")
            updated = EmailDraft(
                **payload.model_dump(),
                id=old.id,
                owner_principal=old.owner_principal,
                status="draft_created",
                version=old.version + 1,
                created_at=old.created_at,
            )
            self._persist_in_tx(exec_fn, updated, "edited", new_version=True)
            return updated

    def approve(self, draft_id: str, owner_principal: str | None = None, actor_principal: str | None = None) -> EmailDraft:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, draft_id, owner_principal)
            if old.status not in ("draft_created", "awaiting_approval"):
                raise ValueError("Draft is not awaiting approval.")
            digest = self._digest(old)
            approved = old.model_copy(update={"status": "approved", "approval_hash": digest})
            self._persist_in_tx(exec_fn, approved, "approved", actor_principal=actor_principal, approval=True)
            return approved

    def send(
        self,
        draft_id: str,
        idempotency_key: str,
        owner_principal: str | None = None,
        actor_principal: str | None = None,
    ) -> EmailDraft:
        if not idempotency_key or len(idempotency_key) > 128:
            raise ValueError("A valid idempotency key is required.")
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, draft_id, owner_principal)
            if old.status == "sent":
                return old
            if old.status != "approved" or not old.approval_hash or old.approval_hash != self._digest(old):
                raise ValueError("Fresh explicit approval is required for this exact draft version.")
            sending = old.model_copy(update={"status": "sending"})
            result = {
                "provider": "mock",
                "delivered": True,
                "message_id": "mock_" + secrets.token_urlsafe(12),
                "idempotency_key": idempotency_key,
                "message": "Mock send completed; no real email was delivered.",
            }
            sent = sending.model_copy(update={"status": "sent", "result": result})
            self._persist_in_tx(exec_fn, sent, "mock_delivery", actor_principal=actor_principal, delivery=result)
            return sent

    def cancel(self, draft_id: str, owner_principal: str | None = None, actor_principal: str | None = None) -> EmailDraft:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, draft_id, owner_principal)
            if old.status in ("sending", "sent"):
                raise ValueError("An email that is sending or sent cannot be cancelled.")
            updated = old.model_copy(update={"status": "cancelled", "approval_hash": None})
            self._persist_in_tx(exec_fn, updated, "cancelled", actor_principal=actor_principal)
            return updated

    def delete(self, draft_id: str, owner_principal: str | None = None, actor_principal: str | None = None) -> None:
        with self._tx() as exec_fn:
            old = self._get_locked(exec_fn, draft_id, owner_principal)
            if old.status == "sent":
                raise ValueError("Sent email history cannot be deleted.")
            self._persist_in_tx(exec_fn, old, "deleted", actor_principal=actor_principal)
            exec_fn("DELETE FROM email_drafts WHERE id=?", (draft_id,))

    def history(self, owner_principal: str | None = None) -> list[dict]:
        with self._tx() as exec_fn:
            if owner_principal is None:
                rows = exec_fn(
                    "SELECT d.draft_id, d.payload, e.owner_principal "
                    "FROM email_deliveries d JOIN email_drafts e ON e.id=d.draft_id ORDER BY d.created_at DESC"
                ).fetchall()
            else:
                rows = exec_fn(
                    "SELECT d.draft_id, d.payload, e.owner_principal "
                    "FROM email_deliveries d JOIN email_drafts e ON e.id=d.draft_id "
                    "WHERE e.owner_principal=? ORDER BY d.created_at DESC",
                    (owner_principal,),
                ).fetchall()
            return [
                {"draft_id": row["draft_id"], "owner_principal": row["owner_principal"], **json.loads(row["payload"])}
                for row in rows
            ]

    def referenced_artifacts(self, owner_principal: str | None = None) -> set[str]:
        """Return all artifact IDs currently referenced by non-deleted drafts."""
        refs: set[str] = set()
        for draft in self.list(owner_principal):
            refs.update(draft.attachments)
        return refs

    @staticmethod
    def _digest(draft: EmailDraft) -> str:
        content = draft.model_dump(exclude={"status", "approval_hash", "created_at", "result"})
        return hashlib.sha256(repr(sorted(content.items())).encode()).hexdigest()
