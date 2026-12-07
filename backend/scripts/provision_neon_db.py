"""Standalone elevated provisioning script for Neon PostgreSQL (Phase 5 Stage 5B).

Responsibilities:
- Connects using `NEON_ADMIN_DATABASE_URL` (elevated direct Neon credential, NEVER used at runtime).
- Applies idempotent synthetic schema & seed data from `backend/db/schema_and_seed.sql`.
- Creates/updates a restricted `SELECT`-only runtime PostgreSQL role (`intent_readonly`).
- Refuses to execute if `NEON_ADMIN_DATABASE_URL` is unset or uses the same username as the runtime role.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import psycopg
from pgvector.psycopg import register_vector
from psycopg import sql

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.mcp.servers.database_server import validate_database_dsn  # noqa: E402
from app.retrieval.vector_store import (  # noqa: E402
    _DEFAULT_DOC_SCHEMA_PATH as _DOC_SQL_PATH,
    AdminDocumentIngestionRepository,
)

_DEFAULT_SQL_PATH = _BACKEND_DIR / "db" / "schema_and_seed.sql"
_ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_APPROVED_TABLES = ("departments", "employees", "projects", "tasks")
_APPROVED_DOCUMENT_TABLES = ("documents", "document_chunks")


def validate_provisioning_inputs(
    *,
    admin_dsn: str | None,
    readonly_role: str,
    readonly_password: str,
) -> tuple[str, str, str]:
    """Validate separated admin DSN and restricted runtime role inputs."""
    if not admin_dsn or not admin_dsn.strip():
        raise ValueError(
            "NEON_ADMIN_DATABASE_URL is required for provisioning; runtime MCP_DATABASE_URL cannot be used."
        )
    validated_admin_dsn = validate_database_dsn(admin_dsn)
    role = readonly_role.strip().lower()
    if not _ROLE_NAME_RE.match(role):
        raise ValueError(
            "readonly_role must match ^[a-z][a-z0-9_]{1,40}$."
        )
    if not readonly_password or len(readonly_password.strip()) < 16:
        raise ValueError(
            "readonly_password must be at least 16 characters."
        )

    admin_user = (urlparse(validated_admin_dsn).username or "").strip().lower()
    if admin_user == role:
        raise ValueError(
            "Provisioning NEON_ADMIN_DATABASE_URL username must differ from the restricted runtime role."
        )
    return validated_admin_dsn, role, readonly_password.strip()


def build_pooled_runtime_template(admin_dsn: str, readonly_role: str) -> str:
    """Derive a masked pooled Neon runtime DSN template without exposing passwords."""
    parsed = urlparse(admin_dsn)
    hostname = parsed.hostname or "db-host"
    if ".aws.neon.tech" in hostname and "-pooler." not in hostname:
        parts = hostname.split(".", 1)
        pooled_host = f"{parts[0]}-pooler.{parts[1]}"
    else:
        pooled_host = hostname
    port = f":{parsed.port}" if parsed.port else ""
    db_name = parsed.path or "/neondb"
    return f"postgresql://{readonly_role}:***PASSWORD***@{pooled_host}{port}{db_name}?sslmode=require"


def provision_database(
    *,
    admin_dsn: str,
    readonly_role: str,
    readonly_password: str,
    sql_path: Path = _DEFAULT_SQL_PATH,
    include_document_schema: bool = False,
    doc_sql_path: Path = _DOC_SQL_PATH,
    conn_factory: Any = psycopg.connect,
    register_vector_fn: Any = register_vector,
) -> str:
    """Create schema, seed synthetic records, and grant SELECT-only privileges to runtime role."""
    validated_admin_dsn, role, password = validate_provisioning_inputs(
        admin_dsn=admin_dsn,
        readonly_role=readonly_role,
        readonly_password=readonly_password,
    )
    ddl_and_seed = sql_path.read_text(encoding="utf-8")

    with conn_factory(validated_admin_dsn, connect_timeout=10) as conn:
        with conn.transaction():
            conn.execute(ddl_and_seed)

            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s",
                (role,),
            ).fetchone()
            role_ident = sql.Identifier(role)
            pw_lit = sql.Literal(password)
            if exists is None:
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
                    ).format(role_ident, pw_lit)
                )
            else:
                conn.execute(
                    sql.SQL(
                        "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
                    ).format(role_ident, pw_lit)
                )

            memberships = conn.execute(
                """
                SELECT parent.rolname
                FROM pg_auth_members m
                JOIN pg_roles member_role ON member_role.oid = m.member
                JOIN pg_roles parent ON parent.oid = m.roleid
                WHERE member_role.rolname = %s
                ORDER BY parent.rolname ASC
                """,
                (role,),
            ).fetchall()
            if memberships:
                unexpected_roles = ", ".join(str(row[0]) for row in memberships)
                raise ValueError(
                    f"Restricted role '{role}' has unexpected pg_auth_members role membership(s): "
                    f"{unexpected_roles}. Provisioning aborted."
                )

            conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(role_ident))
            conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(role_ident))
            conn.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(role_ident))
            conn.execute(sql.SQL("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM {}").format(role_ident))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_ident))
            for table_name in _APPROVED_TABLES:
                conn.execute(
                    sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(
                        sql.Identifier(table_name),
                        role_ident,
                    )
                )

    if include_document_schema:
        doc_repo = AdminDocumentIngestionRepository(
            admin_dsn=validated_admin_dsn,
            conn_factory=conn_factory,
            register_vector_fn=register_vector_fn,
        )
        doc_repo.apply_schema(schema_path=doc_sql_path, readonly_role=role)

    return build_pooled_runtime_template(validated_admin_dsn, role)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Provision Neon PostgreSQL schema, synthetic rows, and SELECT-only role."
    )
    parser.add_argument(
        "--readonly-role",
        default="intent_readonly",
        help="Restricted SELECT-only PostgreSQL role name (default: intent_readonly).",
    )
    parser.add_argument(
        "--sql-file",
        type=Path,
        default=_DEFAULT_SQL_PATH,
        help="Path to SQL schema and synthetic seed file.",
    )
    parser.add_argument(
        "--apply-document-schema",
        action="store_true",
        help="Also apply pgvector document retrieval DDL and grant SELECT on documents/document_chunks.",
    )
    args = parser.parse_args()

    admin_dsn = os.environ.get("NEON_ADMIN_DATABASE_URL")
    readonly_password = os.environ.get("MCP_DB_READONLY_PASSWORD", "")
    template = provision_database(
        admin_dsn=admin_dsn or "",
        readonly_role=args.readonly_role,
        readonly_password=readonly_password,
        sql_path=args.sql_file,
        include_document_schema=args.apply_document_schema,
    )
    print(f"Provisioning completed successfully. Runtime pooled DSN template: {template}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
