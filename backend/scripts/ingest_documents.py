"""Offline CLI for Stage 7B document extraction, embedding generation, and pgvector ingestion.

Security boundaries:
- Connects ONLY using `NEON_ADMIN_DATABASE_URL` (elevated admin credential, never exposed
  to FastAPI runtime or MCP subprocesses).
- Enforces separate database role validation against `MCP_DATABASE_URL` when set.
- Supports dry-run, pipeline-fingerprint idempotency, empty-document protection,
  unambiguous rename reconciliation, incomplete-inventory prune guards, and explicit
  synthetic vs real document partition isolation (`--is-synthetic` vs `--real`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.config import Settings, get_settings  # noqa: E402
from app.llm.providers.gemini import GeminiProvider  # noqa: E402
from app.mcp.servers.database_server import _sanitize_db_error  # noqa: E402
from app.retrieval.ingestion import (  # noqa: E402
    IngestionConfigurationError,
    IngestionReport,
    run_document_ingestion,
)
from app.retrieval.vector_store import AdminDocumentIngestionRepository  # noqa: E402
from app.services.llm_service import LLMService  # noqa: E402


async def run_cli_async(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    llm_service: LLMService | None = None,
    admin_repo: AdminDocumentIngestionRepository | None = None,
) -> tuple[int, IngestionReport | None]:
    """Parse CLI arguments, execute offline ingestion safely, and return (exit_code, report)."""
    parser = argparse.ArgumentParser(
        description="Offline Stage 7B document ingestion CLI into Neon PostgreSQL + pgvector."
    )
    parser.add_argument(
        "--docs-root",
        type=Path,
        default=None,
        help="Document directory root (defaults to MCP_DOCS_ROOT_DIR from Settings).",
    )
    parser.add_argument(
        "--apply-schema",
        action="store_true",
        help="Apply idempotent document pgvector DDL before ingesting.",
    )
    parser.add_argument(
        "--readonly-role",
        default=None,
        help="Optional runtime SELECT-only role to grant SELECT on documents/document_chunks when applying schema.",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Prune indexed records in the target partition missing from a complete inventory scan.",
    )
    parser.add_argument(
        "--file",
        dest="target_file",
        default=None,
        help="Ingest a single repo-relative document path (incompatible with --prune).",
    )
    partition_group = parser.add_mutually_exclusive_group()
    partition_group.add_argument(
        "--is-synthetic",
        action="store_true",
        help="Target the synthetic demonstration partition (is_synthetic=TRUE).",
    )
    partition_group.add_argument(
        "--real",
        action="store_true",
        help="Target the production/real document partition (is_synthetic=FALSE, default).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan, extract, chunk, and compute diffs without calling Gemini or writing Postgres.",
    )
    args = parser.parse_args(argv)

    resolved_settings = settings or get_settings()
    admin_dsn_env = os.environ.get("NEON_ADMIN_DATABASE_URL") or (
        resolved_settings.neon_admin_database_url.get_secret_value()
        if resolved_settings.neon_admin_database_url is not None
        else None
    )
    runtime_dsn_env = os.environ.get("MCP_DATABASE_URL") or (
        resolved_settings.mcp_database_url.get_secret_value()
        if resolved_settings.mcp_database_url is not None
        else None
    )

    repo = admin_repo
    if repo is None:
        if not admin_dsn_env or not admin_dsn_env.strip():
            raise IngestionConfigurationError(
                "NEON_ADMIN_DATABASE_URL must be configured for offline document ingestion."
            )
        repo = AdminDocumentIngestionRepository(
            admin_dsn=admin_dsn_env,
            runtime_dsn=runtime_dsn_env,
        )

    owns_llm = False
    active_llm = llm_service
    if not args.dry_run and active_llm is None:
        provider = GeminiProvider(resolved_settings)
        active_llm = LLMService(provider=provider, settings=resolved_settings)
        owns_llm = True

    try:
        report = await run_document_ingestion(
            settings=resolved_settings,
            admin_repo=repo,
            llm_service=active_llm,
            docs_root=args.docs_root,
            apply_schema=args.apply_schema,
            readonly_role=args.readonly_role,
            prune=args.prune,
            target_file=args.target_file,
            is_synthetic=bool(args.is_synthetic),
            dry_run=bool(args.dry_run),
        )
    finally:
        if owns_llm and active_llm is not None:
            await active_llm.aclose()

    has_failures = report.counts.get("failed", 0) > 0 or report.prune_aborted
    return (1 if has_failures else 0), report


def main(argv: list[str] | None = None) -> int:
    """Synchronous CLI entrypoint emitting structured JSON report and safe exit codes."""
    admin_dsn = os.environ.get("NEON_ADMIN_DATABASE_URL")
    try:
        exit_code, report = asyncio.run(run_cli_async(argv))
    except Exception as exc:  # noqa: BLE001
        safe_msg = _sanitize_db_error(str(exc), admin_dsn)
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": safe_msg,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1

    if report is not None:
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
