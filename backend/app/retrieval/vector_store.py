"""Neon PostgreSQL + pgvector repositories with strict admin vs read-only role isolation."""

from __future__ import annotations

import inspect
import math
import re
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import psycopg
from pgvector import Vector
from pgvector.psycopg import register_vector
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from app.config import EMBEDDING_DIMENSIONS
from app.mcp.servers.database_server import (
    _sanitize_db_error,
    validate_database_dsn,
)
from app.retrieval.schemas import CHUNK_ID_RE, DocumentChunk
from app.skills.schemas import DocumentExcerptRecord

_DEFAULT_DOC_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "db" / "document_retrieval_schema.sql"
_ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_FILTER_MAX_LEN = 200
_DOCUMENT_TABLES = ("documents", "document_chunks")

_REQUIRED_DOCUMENTS_COLUMNS = frozenset(
    {
        "document_id",
        "document_name",
        "relative_path",
        "extension",
        "policy_topic",
        "file_sha256",
        "pipeline_fingerprint",
        "pipeline_version",
        "chunk_size_chars",
        "chunk_overlap_chars",
        "size_bytes",
        "page_count",
        "embedding_model",
        "embedding_dimensions",
        "chunk_count",
        "is_synthetic",
        "created_at",
        "updated_at",
    }
)

_REQUIRED_CHUNKS_COLUMNS = frozenset(
    {
        "chunk_id",
        "document_id",
        "document_name",
        "relative_path",
        "chunk_index",
        "page_number",
        "section",
        "policy_topic",
        "content",
        "content_sha256",
        "char_start",
        "char_end",
        "source_citation",
        "is_synthetic",
        "embedding",
        "created_at",
    }
)


class DocumentVectorStoreError(RuntimeError):
    """Base error raised by document pgvector repository operations."""


class SchemaIncompatibleError(DocumentVectorStoreError):
    """Raised when an existing PostgreSQL schema is missing tables, columns, constraints, or vector(1536)."""


def _validate_role_separation(
    primary_dsn: str,
    secondary_dsn: str | None,
    *,
    primary_name: str,
    secondary_name: str,
) -> str:
    """Validate DSN syntax/TLS and guarantee admin and runtime credentials never share a role."""
    validated_primary = validate_database_dsn(primary_dsn)
    if secondary_dsn is not None and secondary_dsn.strip():
        cleaned_secondary = secondary_dsn.strip()
        primary_user = (urlparse(validated_primary).username or "").strip().lower()
        secondary_user = (urlparse(cleaned_secondary).username or "").strip().lower()
        if cleaned_secondary == validated_primary or (primary_user and primary_user == secondary_user):
            raise ValueError(
                f"{primary_name} and {secondary_name} must use distinct PostgreSQL roles and credentials."
            )
    return validated_primary


def _validate_vector_1536(vector: Sequence[float], *, label: str = "embedding") -> list[float]:
    """Ensure a vector has exact length 1536 and contains only finite numeric values."""
    if not isinstance(vector, Sequence) or isinstance(vector, (str, bytes)):
        raise ValueError(f"{label} must be a sequence of {EMBEDDING_DIMENSIONS} floats.")
    if len(vector) != EMBEDDING_DIMENSIONS:
        raise ValueError(
            f"{label} must have exact dimension {EMBEDDING_DIMENSIONS}, got {len(vector)}."
        )
    cleaned: list[float] = []
    for idx, val in enumerate(vector):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{label}[{idx}] must be numeric.")
        num = float(val)
        if not math.isfinite(num):
            raise ValueError(f"{label}[{idx}] must be finite.")
        cleaned.append(num)
    return cleaned


def _escape_like(term: str) -> str:
    """Escape SQL LIKE/ILIKE wildcards so filters match literal substrings."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _normalize_search_filter(
    value: str | None,
    field_name: str,
    *,
    forbid_paths: bool = False,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Parameter '{field_name}' must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _FILTER_MAX_LEN:
        raise ValueError(f"Parameter '{field_name}' exceeds {_FILTER_MAX_LEN} characters.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Parameter '{field_name}' contains invalid control characters.")
    if forbid_paths and any(tok in cleaned for tok in ("..", "/", "\\", ":", "\x00")):
        raise ValueError(
            f"Invalid '{field_name}': path separators, drive letters, and traversal tokens are prohibited."
        )
    return cleaned


def _row_to_dict(row: Any, columns: Sequence[str] | None = None) -> dict[str, Any]:
    if isinstance(row, dict):
        return row
    if columns is not None:
        return dict(zip(columns, row, strict=True))
    raise SchemaIncompatibleError("Unexpected non-mapping row returned by database cursor.")


def verify_vector_schema(
    conn: Any,
    *,
    expected_dimensions: int = EMBEDDING_DIMENSIONS,
    require_hnsw_index: bool = True,
) -> None:
    """Verify pgvector extension, tables, columns, nullability, FK cascade, HNSW index, and vector(1536)."""
    if expected_dimensions != EMBEDDING_DIMENSIONS:
        raise ValueError(f"expected_dimensions must be {EMBEDDING_DIMENSIONS}.")

    ext_row = conn.execute(
        "SELECT extname FROM pg_extension WHERE extname = 'vector'"
    ).fetchone()
    if ext_row is None:
        raise SchemaIncompatibleError(
            "PostgreSQL extension 'vector' (pgvector) is not installed in the target database."
        )

    col_rows = conn.execute(
        """
        SELECT table_name, column_name, is_nullable
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = ANY(%s)
        ORDER BY table_name ASC, ordinal_position ASC
        """,
        (list(_DOCUMENT_TABLES),),
    ).fetchall()

    columns_by_table: dict[str, dict[str, str]] = {}
    for raw_row in col_rows:
        row = _row_to_dict(raw_row, ("table_name", "column_name", "is_nullable"))
        tname = str(row["table_name"])
        cname = str(row["column_name"])
        nullable = str(row["is_nullable"]).upper()
        columns_by_table.setdefault(tname, {})[cname] = nullable

    for table_name, required_cols in (
        ("documents", _REQUIRED_DOCUMENTS_COLUMNS),
        ("document_chunks", _REQUIRED_CHUNKS_COLUMNS),
    ):
        if table_name not in columns_by_table:
            raise SchemaIncompatibleError(
                f"Required table '{table_name}' does not exist in current schema."
            )
        present = set(columns_by_table[table_name].keys())
        missing = sorted(required_cols - present)
        if missing:
            raise SchemaIncompatibleError(
                f"Existing table '{table_name}' is incompatible; missing column(s): {', '.join(missing)}."
            )
        if columns_by_table[table_name].get("policy_topic") != "YES":
            raise SchemaIncompatibleError(
                f"Existing column '{table_name}.policy_topic' must be nullable (NULL)."
            )

    vec_type_row = conn.execute(
        """
        SELECT format_type(a.atttypid, a.atttypmod) AS formatted_type
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relname = 'document_chunks'
          AND a.attname = 'embedding'
          AND NOT a.attisdropped
        """
    ).fetchone()
    if vec_type_row is None:
        raise SchemaIncompatibleError("Column 'document_chunks.embedding' was not found.")
    formatted_type = str(
        _row_to_dict(vec_type_row, ("formatted_type",))["formatted_type"]
    ).strip().lower()
    expected_type = f"vector({expected_dimensions})"
    if formatted_type != expected_type:
        raise SchemaIncompatibleError(
            f"Incompatible 'document_chunks.embedding' column type: expected '{expected_type}', "
            f"found '{formatted_type}'."
        )

    fk_row = conn.execute(
        """
        SELECT c.confdeltype
        FROM pg_constraint c
        JOIN pg_class rel ON rel.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = rel.relnamespace
        WHERE n.nspname = current_schema()
          AND rel.relname = 'document_chunks'
          AND c.contype = 'f'
        LIMIT 1
        """
    ).fetchone()
    if fk_row is None:
        raise SchemaIncompatibleError(
            "Table 'document_chunks' is missing its foreign key constraint to 'documents'."
        )
    confdeltype = str(_row_to_dict(fk_row, ("confdeltype",))["confdeltype"])
    if confdeltype != "c":
        raise SchemaIncompatibleError(
            "Foreign key on 'document_chunks.document_id' must enforce ON DELETE CASCADE."
        )

    check_rows = conn.execute(
        """
        SELECT pg_get_constraintdef(c.oid) AS constraint_def
        FROM pg_constraint c
        JOIN pg_class rel ON rel.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = rel.relnamespace
        WHERE n.nspname = current_schema()
          AND rel.relname = 'document_chunks'
          AND c.contype = 'c'
        """
    ).fetchall()
    has_exact_chunk_id_check = False
    for raw_chk in check_rows:
        chk_def = str(_row_to_dict(raw_chk, ("constraint_def",))["constraint_def"])
        compact_chk = re.sub(r"\s+", " ", chk_def).replace("::text", "")
        if re.search(r"chunk_id\s*~\s*'\^CHK-\[0-9A-F\]\{32\}\$'", compact_chk):
            has_exact_chunk_id_check = True
            break
    if not has_exact_chunk_id_check:
        raise SchemaIncompatibleError(
            "Table 'document_chunks' is missing or has an incompatible chunk_id constraint; "
            "expected CHECK (chunk_id ~ '^CHK-[0-9A-F]{32}$')."
        )

    if require_hnsw_index:
        idx_rows = conn.execute(
            """
            SELECT indexname, indexdef
            FROM pg_indexes
            WHERE schemaname = current_schema()
              AND tablename = 'document_chunks'
            """
        ).fetchall()
        has_hnsw = False
        for raw_idx in idx_rows:
            idx_dict = _row_to_dict(raw_idx, ("indexname", "indexdef"))
            idx_def = str(idx_dict.get("indexdef") or "").lower()
            if "using hnsw" in idx_def and "vector_cosine_ops" in idx_def:
                has_hnsw = True
                break
        if not has_hnsw:
            raise SchemaIncompatibleError(
                "Table 'document_chunks' is missing required HNSW cosine index "
                "(USING hnsw (embedding vector_cosine_ops))."
            )


class AdminDocumentIngestionRepository:
    """Privileged pgvector repository for offline schema migration and atomic document ingestion.

    Must ONLY be instantiated inside offline administration/CLI processes using
    `NEON_ADMIN_DATABASE_URL`. Never exposed to FastAPI runtime dependencies or MCP servers.
    """

    def __init__(
        self,
        *,
        admin_dsn: str,
        runtime_dsn: str | None = None,
        conn_factory: Any = psycopg.connect,
        register_vector_fn: Any = register_vector,
        connect_timeout: int = 10,
    ) -> None:
        validated = _validate_role_separation(
            admin_dsn,
            runtime_dsn,
            primary_name="NEON_ADMIN_DATABASE_URL",
            secondary_name="MCP_DATABASE_URL",
        )
        self._raw_dsn = validated
        self._conn_factory = conn_factory
        self._register_vector_fn = register_vector_fn
        self._connect_timeout = int(connect_timeout)

    def _connect(self, *, register_vec: bool = True) -> Any:
        conn = self._conn_factory(
            self._raw_dsn,
            connect_timeout=self._connect_timeout,
            row_factory=dict_row,
        )
        if register_vec and self._register_vector_fn is not None:
            self._register_vector_fn(conn)
        return conn

    def apply_schema(
        self,
        schema_path: Path = _DEFAULT_DOC_SCHEMA_PATH,
        *,
        readonly_role: str | None = None,
    ) -> None:
        """Apply document pgvector DDL, optionally grant SELECT to readonly role, and verify schema."""
        ddl_sql = schema_path.read_text(encoding="utf-8")
        role: str | None = None
        if readonly_role is not None and readonly_role.strip():
            role = readonly_role.strip().lower()
            if not _ROLE_NAME_RE.match(role):
                raise ValueError("readonly_role must match ^[a-z][a-z0-9_]{1,40}$.")
            admin_user = (urlparse(self._raw_dsn).username or "").strip().lower()
            if admin_user == role:
                raise ValueError("NEON_ADMIN_DATABASE_URL username must differ from readonly_role.")

        try:
            with self._connect(register_vec=False) as conn:
                with conn.transaction():
                    conn.execute(ddl_sql)
                    if role is not None:
                        role_ident = sql.Identifier(role)
                        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_ident))
                        for table_name in _DOCUMENT_TABLES:
                            tbl_ident = sql.Identifier(table_name)
                            conn.execute(
                                sql.SQL("REVOKE ALL ON TABLE {} FROM {}").format(tbl_ident, role_ident)
                            )
                            conn.execute(
                                sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(tbl_ident, role_ident)
                            )
                    if self._register_vector_fn is not None:
                        self._register_vector_fn(conn)
                    verify_vector_schema(
                        conn,
                        expected_dimensions=EMBEDDING_DIMENSIONS,
                        require_hnsw_index=True,
                    )
        except SchemaIncompatibleError:
            raise
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Failed to apply/verify document pgvector schema: {type(exc).__name__}: {safe}"
            ) from exc

    def verify_schema(self) -> None:
        """Preflight-check existing database tables, constraints, HNSW index, and vector(1536)."""
        try:
            with self._connect(register_vec=False) as conn:
                verify_vector_schema(
                    conn,
                    expected_dimensions=EMBEDDING_DIMENSIONS,
                    require_hnsw_index=True,
                )
        except SchemaIncompatibleError:
            raise
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Document schema verification failed: {type(exc).__name__}: {safe}"
            ) from exc

    def get_document_state(
        self,
        *,
        document_id: str,
    ) -> dict[str, Any] | None:
        """Fetch stored metadata and pipeline fingerprint for a single document_id."""
        try:
            with self._connect(register_vec=False) as conn:
                row = conn.execute(
                    """
                    SELECT document_id, document_name, relative_path, extension, policy_topic,
                           file_sha256, pipeline_fingerprint, pipeline_version,
                           chunk_size_chars, chunk_overlap_chars, size_bytes, page_count,
                           embedding_model, embedding_dimensions, chunk_count, is_synthetic
                    FROM documents
                    WHERE document_id = %s
                    """,
                    (document_id,),
                ).fetchone()
            return dict(row) if row is not None else None
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Failed to read document state: {type(exc).__name__}: {safe}"
            ) from exc

    def list_documents_for_sync(
        self,
        *,
        is_synthetic: bool,
    ) -> list[dict[str, Any]]:
        """List stored documents within a single is_synthetic partition for CLI sync/rename checks."""
        try:
            with self._connect(register_vec=False) as conn:
                rows = conn.execute(
                    """
                    SELECT document_id, document_name, relative_path, file_sha256,
                           pipeline_fingerprint, embedding_model, embedding_dimensions, is_synthetic
                    FROM documents
                    WHERE is_synthetic = %s
                    ORDER BY relative_path ASC
                    """,
                    (bool(is_synthetic),),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Failed to list partition documents: {type(exc).__name__}: {safe}"
            ) from exc

    def replace_document_and_chunks(
        self,
        *,
        doc_record: dict[str, Any],
        chunks: Sequence[DocumentChunk],
        embeddings: Sequence[Sequence[float]],
        pre_lock_verifier: Callable[[], None] | None = None,
        delete_previous_document_id: str | None = None,
    ) -> None:
        """Atomically upsert document metadata and replace all chunks under advisory lock."""
        if not chunks:
            raise ValueError("Refusing to write a document with zero chunks.")
        if len(chunks) != len(embeddings):
            raise ValueError(
                f"Chunk count ({len(chunks)}) does not match embedding count ({len(embeddings)})."
            )
        if int(doc_record.get("embedding_dimensions", 0)) != EMBEDDING_DIMENSIONS:
            raise ValueError(f"embedding_dimensions must be {EMBEDDING_DIMENSIONS}.")

        target_doc_id = str(doc_record["document_id"])
        target_is_synthetic = bool(doc_record["is_synthetic"])

        validated_vectors = [
            Vector(_validate_vector_1536(vec, label=f"embeddings[{idx}]"))
            for idx, vec in enumerate(embeddings)
        ]
        for chunk in chunks:
            if not CHUNK_ID_RE.match(chunk.chunk_id):
                raise ValueError("All chunks must have a valid CHK-<32 uppercase hex> chunk_id.")
            if chunk.document_id != target_doc_id:
                raise ValueError("All chunks must share the target document_id.")
            if bool(chunk.is_synthetic) != target_is_synthetic:
                raise ValueError("All chunks must match the document's is_synthetic partition.")

        lock_ids = sorted(
            {
                tid
                for tid in (target_doc_id, delete_previous_document_id)
                if tid is not None and tid.strip()
            }
        )

        try:
            with self._connect(register_vec=True) as conn:
                with conn.transaction():
                    for lock_key in lock_ids:
                        conn.execute(
                            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                            (lock_key,),
                        )

                    if pre_lock_verifier is not None:
                        pre_lock_verifier()

                    existing = conn.execute(
                        "SELECT is_synthetic FROM documents WHERE document_id = %s",
                        (target_doc_id,),
                    ).fetchone()
                    if existing is not None:
                        existing_synth = bool(
                            _row_to_dict(existing, ("is_synthetic",))["is_synthetic"]
                        )
                        if existing_synth != target_is_synthetic:
                            raise DocumentVectorStoreError(
                                "Partition conflict: existing document row belongs to the opposite "
                                "is_synthetic partition."
                            )

                    conn.execute(
                        """
                        INSERT INTO documents (
                            document_id, document_name, relative_path, extension, policy_topic,
                            file_sha256, pipeline_fingerprint, pipeline_version,
                            chunk_size_chars, chunk_overlap_chars, size_bytes, page_count,
                            embedding_model, embedding_dimensions, chunk_count, is_synthetic,
                            created_at, updated_at
                        )
                        VALUES (
                            %(document_id)s, %(document_name)s, %(relative_path)s, %(extension)s,
                            %(policy_topic)s, %(file_sha256)s, %(pipeline_fingerprint)s,
                            %(pipeline_version)s, %(chunk_size_chars)s, %(chunk_overlap_chars)s,
                            %(size_bytes)s, %(page_count)s, %(embedding_model)s,
                            %(embedding_dimensions)s, %(chunk_count)s, %(is_synthetic)s,
                            NOW(), NOW()
                        )
                        ON CONFLICT (document_id) DO UPDATE SET
                            document_name = EXCLUDED.document_name,
                            relative_path = EXCLUDED.relative_path,
                            extension = EXCLUDED.extension,
                            policy_topic = EXCLUDED.policy_topic,
                            file_sha256 = EXCLUDED.file_sha256,
                            pipeline_fingerprint = EXCLUDED.pipeline_fingerprint,
                            pipeline_version = EXCLUDED.pipeline_version,
                            chunk_size_chars = EXCLUDED.chunk_size_chars,
                            chunk_overlap_chars = EXCLUDED.chunk_overlap_chars,
                            size_bytes = EXCLUDED.size_bytes,
                            page_count = EXCLUDED.page_count,
                            embedding_model = EXCLUDED.embedding_model,
                            embedding_dimensions = EXCLUDED.embedding_dimensions,
                            chunk_count = EXCLUDED.chunk_count,
                            is_synthetic = EXCLUDED.is_synthetic,
                            updated_at = NOW()
                        """,
                        {
                            "document_id": target_doc_id,
                            "document_name": doc_record["document_name"],
                            "relative_path": doc_record["relative_path"],
                            "extension": doc_record["extension"],
                            "policy_topic": doc_record.get("policy_topic"),
                            "file_sha256": doc_record["file_sha256"],
                            "pipeline_fingerprint": doc_record["pipeline_fingerprint"],
                            "pipeline_version": doc_record["pipeline_version"],
                            "chunk_size_chars": int(doc_record["chunk_size_chars"]),
                            "chunk_overlap_chars": int(doc_record["chunk_overlap_chars"]),
                            "size_bytes": int(doc_record["size_bytes"]),
                            "page_count": doc_record.get("page_count"),
                            "embedding_model": doc_record["embedding_model"],
                            "embedding_dimensions": EMBEDDING_DIMENSIONS,
                            "chunk_count": len(chunks),
                            "is_synthetic": target_is_synthetic,
                        },
                    )

                    conn.execute(
                        "DELETE FROM document_chunks WHERE document_id = %s",
                        (target_doc_id,),
                    )

                    chunk_rows = [
                        (
                            chunk.chunk_id,
                            chunk.document_id,
                            chunk.document_name,
                            chunk.relative_path,
                            chunk.chunk_index,
                            chunk.page_number,
                            chunk.section,
                            chunk.policy_topic,
                            chunk.text,
                            chunk.content_sha256,
                            chunk.char_start,
                            chunk.char_end,
                            chunk.source_citation,
                            bool(chunk.is_synthetic),
                            vec,
                        )
                        for chunk, vec in zip(chunks, validated_vectors, strict=True)
                    ]

                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO document_chunks (
                                chunk_id, document_id, document_name, relative_path,
                                chunk_index, page_number, section, policy_topic,
                                content, content_sha256, char_start, char_end,
                                source_citation, is_synthetic, embedding
                            )
                            VALUES (
                                %s, %s, %s, %s,
                                %s, %s, %s, %s,
                                %s, %s, %s, %s,
                                %s, %s, %s
                            )
                            """,
                            chunk_rows,
                        )

                    if delete_previous_document_id and delete_previous_document_id != target_doc_id:
                        conn.execute(
                            """
                            DELETE FROM documents
                            WHERE document_id = %s AND is_synthetic = %s
                            """,
                            (delete_previous_document_id, target_is_synthetic),
                        )
        except DocumentVectorStoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Atomic document replacement failed: {type(exc).__name__}: {safe}"
            ) from exc

    def prune_documents_by_paths(
        self,
        *,
        keep_relative_paths: Sequence[str],
        is_synthetic: bool,
    ) -> list[str]:
        """Prune documents within a single is_synthetic partition absent from keep_relative_paths."""
        target_synth = bool(is_synthetic)
        paths_list = list(keep_relative_paths)
        try:
            with self._connect(register_vec=False) as conn:
                with conn.transaction():
                    conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"documents_prune:{target_synth}",),
                    )
                    if paths_list:
                        rows = conn.execute(
                            """
                            DELETE FROM documents
                            WHERE is_synthetic = %s
                              AND NOT (relative_path = ANY(%s))
                            RETURNING relative_path
                            """,
                            (target_synth, paths_list),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            """
                            DELETE FROM documents
                            WHERE is_synthetic = %s
                            RETURNING relative_path
                            """,
                            (target_synth,),
                        ).fetchall()
            return [
                str(_row_to_dict(r, ("relative_path",))["relative_path"])
                for r in rows
            ]
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Scoped document pruning failed: {type(exc).__name__}: {safe}"
            ) from exc


class ReadOnlyDocumentVectorRepository:
    """Read-only pgvector similarity & document repository using MCP_DATABASE_URL.

    Runtime guarantees:
    - Connects using restricted SELECT-only credentials (`MCP_DATABASE_URL`).
    - Explicitly rejects credentials identical to or sharing a username with `NEON_ADMIN_DATABASE_URL`.
    - Disables server-side prepared statements (`prepare_threshold=None`) for Neon `-pooler`.
    - Wraps every query inside `SET TRANSACTION READ ONLY` + local `statement_timeout`.
    - Exposes zero write methods and rejects any non-SELECT SQL locally.
    """

    def __init__(
        self,
        *,
        dsn: str | None = None,
        pool: Any | None = None,
        admin_dsn: str | None = None,
        statement_timeout_ms: int = 5000,
        max_rows: int = 50,
        candidate_limit: int = 25,
        min_size: int = 1,
        max_size: int = 5,
        acquire_timeout_seconds: float = 10.0,
        register_vector_fn: Any = register_vector,
    ) -> None:
        if not 500 <= int(statement_timeout_ms) <= 30000:
            raise ValueError("statement_timeout_ms must be between 500 and 30000.")
        if not 1 <= int(max_rows) <= 200:
            raise ValueError("max_rows must be between 1 and 200.")
        if not 1 <= int(candidate_limit) <= 100:
            raise ValueError("candidate_limit must be between 1 and 100.")
        if not 0.05 <= float(acquire_timeout_seconds) <= 60.0:
            raise ValueError("acquire_timeout_seconds must be between 0.05 and 60.0.")

        self._statement_timeout_ms = int(statement_timeout_ms)
        self._max_rows = int(max_rows)
        self._candidate_limit = int(candidate_limit)
        self._acquire_timeout_seconds = float(acquire_timeout_seconds)
        self._raw_dsn: str | None = None
        self._register_vector_fn = register_vector_fn
        self._opened: bool = pool is not None
        self._has_connected_once: bool = False
        self._probe_lock = threading.Lock()

        if pool is not None:
            if dsn is not None or admin_dsn is not None:
                _validate_role_separation(
                    dsn or "postgresql://readonly:pass@localhost/db",
                    admin_dsn,
                    primary_name="MCP_DATABASE_URL",
                    secondary_name="NEON_ADMIN_DATABASE_URL",
                )
            self._pool = pool
        else:
            if dsn is None:
                raise ValueError("Either pool or dsn must be supplied.")
            validated = _validate_role_separation(
                dsn,
                admin_dsn,
                primary_name="MCP_DATABASE_URL",
                secondary_name="NEON_ADMIN_DATABASE_URL",
            )
            self._raw_dsn = validated

            def _configure_conn(conn: Any) -> None:
                if self._register_vector_fn is not None:
                    self._register_vector_fn(conn)

            pool_kwargs: dict[str, Any] = {
                "conninfo": validated,
                "min_size": min_size,
                "max_size": max_size,
                "open": False,
                "configure": _configure_conn,
                "timeout": self._acquire_timeout_seconds,
                "max_idle": 300.0,
                "max_lifetime": 1800.0,
                "reconnect_timeout": 15.0,
                "kwargs": {
                    "prepare_threshold": None,
                    "row_factory": dict_row,
                    "connect_timeout": 5,
                },
            }
            if hasattr(ConnectionPool, "check_connection"):
                pool_kwargs["check"] = ConnectionPool.check_connection
            self._pool = ConnectionPool(**pool_kwargs)

    def _acquire_connection(self) -> Any:
        """Acquire a pooled connection using bounded timeout when supported by the pool."""
        if isinstance(self._pool, ConnectionPool):
            return self._pool.connection(timeout=self._acquire_timeout_seconds)
        try:
            sig = inspect.signature(self._pool.connection)
            if "timeout" in sig.parameters:
                return self._pool.connection(timeout=self._acquire_timeout_seconds)
        except (TypeError, ValueError):
            pass
        return self._pool.connection()

    def open(self, *, wait: bool = False, timeout: float = 10.0) -> None:
        """Open underlying connection pool without blocking MCP startup by default."""
        open_fn = getattr(self._pool, "open", None)
        if callable(open_fn):
            if wait:
                open_fn(wait=True, timeout=timeout)
            else:
                open_fn(wait=False)
        self._opened = True

    def close(self) -> None:
        """Close underlying connection pool if supported."""
        self._opened = False
        close_fn = getattr(self._pool, "close", None)
        if callable(close_fn):
            close_fn()

    def check_ready(self) -> Literal["ok", "not_ready", "unavailable"]:
        """Run a coalesced, bounded, read-only SQL probe over the vector pool."""
        if not self._opened:
            return "not_ready"
        with self._probe_lock:
            try:
                with self._acquire_connection() as conn:
                    with conn.transaction():
                        conn.execute("SET TRANSACTION READ ONLY")
                        conn.execute(
                            "SELECT set_config('statement_timeout', %s, true)",
                            (str(self._statement_timeout_ms),),
                        )
                        cursor = conn.execute("SELECT 1 AS ready")
                        row = cursor.fetchone()
                if row is None:
                    return "unavailable"
                ok = row.get("ready") == 1 if isinstance(row, dict) else (bool(row) and row[0] == 1)
                if ok:
                    self._has_connected_once = True
                    return "ok"
                return "unavailable"
            except (PoolTimeout, TimeoutError):
                return "not_ready" if not self._has_connected_once else "unavailable"
            except Exception:  # noqa: BLE001
                return "unavailable"

    def _run_readonly_select(
        self,
        sql_query: str,
        params: Sequence[Any],
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a strictly parameterized SELECT inside SET TRANSACTION READ ONLY."""
        if not sql_query.lstrip().upper().startswith("SELECT "):
            raise ValueError("ReadOnlyDocumentVectorRepository permits SELECT queries only.")

        fetch_cap = min(limit or self._max_rows, self._max_rows)
        try:
            with self._acquire_connection() as conn:
                with conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(self._statement_timeout_ms),),
                    )
                    cursor = conn.execute(sql_query, params)
                    rows = cursor.fetchmany(fetch_cap)
            return [dict(row) for row in rows]
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"PostgreSQL read-only vector query failed: {type(exc).__name__}: {safe}"
            ) from exc

    def verify_schema(self) -> None:
        """Verify compatible document/chunk pgvector schema inside a read-only transaction."""
        try:
            with self._acquire_connection() as conn:
                with conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (str(self._statement_timeout_ms),),
                    )
                    verify_vector_schema(
                        conn,
                        expected_dimensions=EMBEDDING_DIMENSIONS,
                        require_hnsw_index=False,
                    )
        except SchemaIncompatibleError:
            raise
        except Exception as exc:  # noqa: BLE001
            safe = _sanitize_db_error(str(exc), self._raw_dsn)
            raise DocumentVectorStoreError(
                f"Read-only vector schema check failed: {type(exc).__name__}: {safe}"
            ) from exc

    def list_documents(self, *, include_synthetic: bool = True) -> list[dict[str, Any]]:
        """List indexed documents cleanly using parameterized SELECT."""
        clauses: list[str] = []
        params: list[Any] = []
        if not include_synthetic:
            clauses.append("is_synthetic = FALSE")
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        query = (
            "SELECT document_id, document_name, relative_path, extension, policy_topic, "
            "file_sha256, size_bytes, page_count, chunk_count, embedding_model, "
            "embedding_dimensions, is_synthetic, created_at, updated_at "
            f"FROM documents {where_sql}ORDER BY relative_path ASC LIMIT %s"
        )
        params.append(self._max_rows)
        return self._run_readonly_select(query, params)

    @staticmethod
    def _build_chunk_filter_clauses(
        *,
        policy_topic: str | None,
        document_name: str | None,
        include_synthetic: bool,
    ) -> tuple[list[str], list[Any]]:
        topic_filter = _normalize_search_filter(policy_topic, "policy_topic")
        doc_filter = _normalize_search_filter(
            document_name,
            "document_name",
            forbid_paths=True,
        )
        clauses: list[str] = []
        params: list[Any] = []
        if not include_synthetic:
            clauses.append("is_synthetic = FALSE")
        if topic_filter:
            clauses.append(r"policy_topic ILIKE %s ESCAPE '\'")
            params.append(_escape_like(topic_filter))
        if doc_filter:
            clauses.append(r"document_name ILIKE %s ESCAPE '\'")
            params.append(_escape_like(doc_filter))
        return clauses, params

    @staticmethod
    def _rows_to_excerpts(rows: list[dict[str, Any]]) -> list[DocumentExcerptRecord]:
        excerpts: list[DocumentExcerptRecord] = []
        for row in rows:
            score = round(min(1.0, max(0.0, float(row["relevance_score"]))), 4)
            excerpts.append(
                DocumentExcerptRecord(
                    document_name=str(row["document_name"]),
                    relative_path=row.get("relative_path") or str(row["document_name"]),
                    section=str(row["section"]),
                    policy_topic=row.get("policy_topic"),
                    excerpt=str(row["content"]),
                    relevance_score=score,
                    is_synthetic=bool(row["is_synthetic"]),
                    document_id=str(row["document_id"]),
                    chunk_id=str(row["chunk_id"]),
                    chunk_index=int(row["chunk_index"]),
                    page_number=row.get("page_number"),
                    char_start=int(row["char_start"]),
                    char_end=int(row["char_end"]),
                    source_citation=str(row["source_citation"]),
                    content_sha256=str(row["content_sha256"]),
                )
            )
        return excerpts

    def search_similar_chunks(
        self,
        *,
        query_embedding: Sequence[float],
        top_k: int = 10,
        policy_topic: str | None = None,
        document_name: str | None = None,
        include_synthetic: bool = True,
    ) -> list[DocumentExcerptRecord]:
        """Run bounded pgvector cosine similarity search returning grounded DocumentExcerptRecords."""
        validated_vec = _validate_vector_1536(query_embedding, label="query_embedding")
        if int(top_k) < 1:
            raise ValueError("top_k must be >= 1.")
        effective_k = min(int(top_k), self._candidate_limit, self._max_rows)

        clauses, filter_params = self._build_chunk_filter_clauses(
            policy_topic=policy_topic,
            document_name=document_name,
            include_synthetic=include_synthetic,
        )
        vec_param = Vector(validated_vec)
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        sql_query = (
            "SELECT chunk_id, document_id, document_name, relative_path, chunk_index, page_number, section, "
            "policy_topic, content, content_sha256, char_start, char_end, source_citation, "
            "is_synthetic, GREATEST(0.0, LEAST(1.0, 1.0 - (embedding <=> %s::vector))) AS relevance_score "
            f"FROM document_chunks {where_sql}"
            "ORDER BY embedding <=> %s::vector ASC, document_id ASC, chunk_index ASC "
            "LIMIT %s"
        )
        all_params = [vec_param, *filter_params, vec_param, effective_k]
        rows = self._run_readonly_select(sql_query, all_params, limit=effective_k)
        return self._rows_to_excerpts(rows)

    def search_lexical_chunks(
        self,
        *,
        search_query: str | None = None,
        policy_topic: str | None = None,
        document_name: str | None = None,
        top_k: int = 10,
        include_synthetic: bool = True,
    ) -> list[DocumentExcerptRecord]:
        """Run bounded parameterized FTS/ILIKE lexical search over indexed document_chunks."""
        if int(top_k) < 1:
            raise ValueError("top_k must be >= 1.")
        effective_k = min(int(top_k), self._candidate_limit, self._max_rows)

        text_filter = _normalize_search_filter(search_query, "search_query")
        clauses, filter_params = self._build_chunk_filter_clauses(
            policy_topic=policy_topic,
            document_name=document_name,
            include_synthetic=include_synthetic,
        )

        if text_filter is not None:
            fts_doc = (
                "to_tsvector('simple', "
                "COALESCE(document_name, '') || ' ' || COALESCE(policy_topic, '') || ' ' || "
                "COALESCE(section, '') || ' ' || COALESCE(content, ''))"
            )
            like_pattern = _escape_like(text_filter)
            clauses.append(
                f"({fts_doc} @@ plainto_tsquery('simple', %s) "
                r"OR content ILIKE %s ESCAPE '\' "
                r"OR section ILIKE %s ESCAPE '\' "
                r"OR document_name ILIKE %s ESCAPE '\' "
                r"OR COALESCE(policy_topic, '') ILIKE %s ESCAPE '\')"
            )
            where_sql = f"WHERE {' AND '.join(clauses)} "
            sql_query = (
                "SELECT chunk_id, document_id, document_name, relative_path, chunk_index, page_number, section, "
                "policy_topic, content, content_sha256, char_start, char_end, source_citation, is_synthetic, "
                f"LEAST(1.0, GREATEST(0.0, ts_rank_cd({fts_doc}, plainto_tsquery('simple', %s)))) AS relevance_score "
                f"FROM document_chunks {where_sql}"
                "ORDER BY relevance_score DESC, document_id ASC, chunk_index ASC "
                "LIMIT %s"
            )
            all_params: list[Any] = [
                text_filter,
                *filter_params,
                text_filter,
                like_pattern,
                like_pattern,
                like_pattern,
                like_pattern,
                effective_k,
            ]
        else:
            where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
            sql_query = (
                "SELECT chunk_id, document_id, document_name, relative_path, chunk_index, page_number, section, "
                "policy_topic, content, content_sha256, char_start, char_end, source_citation, is_synthetic, "
                "0.75 AS relevance_score "
                f"FROM document_chunks {where_sql}"
                "ORDER BY document_id ASC, chunk_index ASC "
                "LIMIT %s"
            )
            all_params = [*filter_params, effective_k]

        rows = self._run_readonly_select(sql_query, all_params, limit=effective_k)
        return self._rows_to_excerpts(rows)
