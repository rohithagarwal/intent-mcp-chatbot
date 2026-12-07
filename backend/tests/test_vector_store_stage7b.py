"""Stage 7B-2 tests: pgvector schema, preflight compatibility, role separation, and repository operations."""

from __future__ import annotations

import asyncio
import copy
import os
import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pgvector import Vector

from pydantic import ValidationError

from app.config import EMBEDDING_DIMENSIONS, Settings
from app.mcp.runtime import build_mcp_server_configs
from app.retrieval.chunker import chunk_document
from app.retrieval.extractors import extract_document
from app.retrieval.schemas import CHUNK_ID_RE, DocumentChunk
from app.retrieval.vector_store import (
    _REQUIRED_CHUNKS_COLUMNS,
    _REQUIRED_DOCUMENTS_COLUMNS,
    AdminDocumentIngestionRepository,
    DocumentVectorStoreError,
    ReadOnlyDocumentVectorRepository,
    SchemaIncompatibleError,
    verify_vector_schema,
)
from app.services.llm_service import LLMService
from app.llm.providers.gemini import GeminiProvider
from app.skills.schemas import DocumentExcerptRecord
from scripts.provision_neon_db import provision_database

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_DOC_SCHEMA_PATH = _BACKEND_DIR / "db" / "document_retrieval_schema.sql"
_ADMIN_DSN = "postgresql://neon_admin:SuperAdminSecretPass99@ep-test-1.us-east-2.aws.neon.tech/neondb?sslmode=require"
_READONLY_DSN = "postgresql://intent_readonly:ReadOnlySecretPass99@ep-test-1-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"


class _FakeCursor:
    def __init__(self, conn: _FakePgConnection, rows: list[dict[str, Any]] | None = None) -> None:
        self._conn = conn
        self._rows = rows or []

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        return list(self._rows[:size])

    def executemany(self, query: str, seq_of_params: list[Any]) -> None:
        for params in seq_of_params:
            self._conn.execute(query, params)

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        return None


class _FakePgConnection:
    """In-memory transactional fake simulating PostgreSQL catalog metadata & vector operations."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self._tx_snapshot: dict[str, Any] | None = None
        self.executed: list[tuple[str, Any]] = []
        self.vector_registered = False

    def __enter__(self) -> _FakePgConnection:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    @contextmanager
    def transaction(self) -> Any:
        snapshot = copy.deepcopy(self._state)
        try:
            yield
        except Exception:
            self._state.clear()
            self._state.update(snapshot)
            raise

    def execute(self, query: Any, params: Any = None) -> _FakeCursor:
        query_str = query.as_string(None) if hasattr(query, "as_string") else str(query)
        self.executed.append((query_str, params))
        upper = " ".join(query_str.split()).upper()

        # Simulation hook for rollback / SQL error tests
        fail_substr = self._state.get("fail_on_sql_substring")
        if fail_substr and fail_substr.upper() in upper:
            raise RuntimeError(f"Simulated SQL failure on '{fail_substr}' SECRET_LEAK_TOKEN")

        if upper.startswith("SET TRANSACTION READ ONLY"):
            self._state["readonly_tx_count"] = self._state.get("readonly_tx_count", 0) + 1
            return _FakeCursor(self)

        if "SET_CONFIG('STATEMENT_TIMEOUT'" in upper:
            return _FakeCursor(self)

        if "PG_ADVISORY_XACT_LOCK" in upper:
            self._state.setdefault("locks", []).append(params[0])
            return _FakeCursor(self)

        if "CREATE EXTENSION" in upper and "DOCUMENT_CHUNKS" in upper:
            # Simulates DDL execution unless database was pre-populated with stale schema
            if not self._state.get("tables_already_exist"):
                self._state["has_vector_ext"] = True
                self._state["tables"] = {
                    "documents": {c: ("YES" if c in {"policy_topic", "page_count"} else "NO") for c in _REQUIRED_DOCUMENTS_COLUMNS},
                    "document_chunks": {c: ("YES" if c in {"policy_topic", "page_number"} else "NO") for c in _REQUIRED_CHUNKS_COLUMNS},
                }
                self._state["embedding_col_type"] = "vector(1536)"
                self._state["fk_confdeltype"] = "c"
                self._state["check_constraints"] = [
                    "CHECK ((chunk_id ~ '^CHK-[0-9A-F]{32}$'::text))"
                ]
                self._state["has_hnsw_index"] = True
            return _FakeCursor(self)

        if "FROM PG_EXTENSION" in upper:
            if self._state.get("has_vector_ext", False):
                return _FakeCursor(self, [{"extname": "vector"}])
            return _FakeCursor(self, [])

        if "FROM INFORMATION_SCHEMA.COLUMNS" in upper:
            rows: list[dict[str, Any]] = []
            for tname, cols in sorted(self._state.get("tables", {}).items()):
                for cname, nullable in sorted(cols.items()):
                    rows.append({"table_name": tname, "column_name": cname, "is_nullable": nullable})
            return _FakeCursor(self, rows)

        if "FORMAT_TYPE(A.ATTTYPID" in upper:
            fmt = self._state.get("embedding_col_type")
            return _FakeCursor(self, [{"formatted_type": fmt}] if fmt else [])

        if "FROM PG_CONSTRAINT" in upper:
            if "CONTYPE = 'C'" in upper:
                return _FakeCursor(
                    self,
                    [
                        {"constraint_def": cdef}
                        for cdef in self._state.get("check_constraints", [])
                    ],
                )
            cdel = self._state.get("fk_confdeltype")
            return _FakeCursor(self, [{"confdeltype": cdel}] if cdel else [])

        if "FROM PG_INDEXES" in upper:
            if self._state.get("has_hnsw_index"):
                return _FakeCursor(
                    self,
                    [
                        {
                            "indexname": "idx_document_chunks_embedding_hnsw",
                            "indexdef": "CREATE INDEX idx_document_chunks_embedding_hnsw ON public.document_chunks USING hnsw (embedding vector_cosine_ops)",
                        }
                    ],
                )
            return _FakeCursor(self, [])

        if "FROM PG_ROLES WHERE ROLNAME" in upper:
            role = params[0]
            return _FakeCursor(self, [{"?column?": 1}] if role in self._state.get("roles", {}) else [])

        if "FROM PG_AUTH_MEMBERS" in upper:
            return _FakeCursor(self, [])

        if upper.startswith(("CREATE ROLE", "ALTER ROLE", "GRANT ", "REVOKE ")):
            self._state.setdefault("grants", []).append(query_str)
            return _FakeCursor(self)

        if "SELECT IS_SYNTHETIC FROM DOCUMENTS WHERE DOCUMENT_ID" in upper:
            doc = self._state.get("docs", {}).get(params[0])
            return _FakeCursor(self, [{"is_synthetic": doc["is_synthetic"]}] if doc else [])

        if "FROM DOCUMENTS" in upper and upper.startswith("SELECT "):
            docs = list(self._state.get("docs", {}).values())
            if "WHERE DOCUMENT_ID = %S" in upper:
                row = self._state.get("docs", {}).get(params[0])
                return _FakeCursor(self, [copy.deepcopy(row)] if row else [])
            if "WHERE IS_SYNTHETIC = FALSE" in upper:
                docs = [d for d in docs if not d["is_synthetic"]]
            elif "WHERE IS_SYNTHETIC = %S" in upper and params:
                docs = [d for d in docs if bool(d["is_synthetic"]) == bool(params[0])]
            return _FakeCursor(self, sorted(docs, key=lambda d: d["relative_path"]))

        if upper.startswith("INSERT INTO DOCUMENTS"):
            rec = dict(params)
            self._state.setdefault("docs", {})[rec["document_id"]] = rec
            return _FakeCursor(self)

        if upper.startswith("DELETE FROM DOCUMENT_CHUNKS WHERE DOCUMENT_ID"):
            doc_id = params[0]
            chunks = self._state.setdefault("chunks", [])
            self._state["chunks"] = [c for c in chunks if c["document_id"] != doc_id]
            return _FakeCursor(self)

        if upper.startswith("INSERT INTO DOCUMENT_CHUNKS"):
            (
                chunk_id,
                doc_id,
                doc_name,
                rel_path,
                chunk_index,
                page_number,
                section,
                policy_topic,
                content,
                content_sha256,
                char_start,
                char_end,
                source_citation,
                is_synthetic,
                embedding,
            ) = params
            self._state.setdefault("chunks", []).append(
                {
                    "chunk_id": chunk_id,
                    "document_id": doc_id,
                    "document_name": doc_name,
                    "relative_path": rel_path,
                    "chunk_index": chunk_index,
                    "page_number": page_number,
                    "section": section,
                    "policy_topic": policy_topic,
                    "content": content,
                    "content_sha256": content_sha256,
                    "char_start": char_start,
                    "char_end": char_end,
                    "source_citation": source_citation,
                    "is_synthetic": is_synthetic,
                    "embedding": embedding,
                }
            )
            return _FakeCursor(self)

        if upper.startswith("DELETE FROM DOCUMENTS WHERE DOCUMENT_ID"):
            doc_id, synth = params
            docs = self._state.setdefault("docs", {})
            if doc_id in docs and bool(docs[doc_id]["is_synthetic"]) == bool(synth):
                del docs[doc_id]
                self._state["chunks"] = [
                    c for c in self._state.get("chunks", []) if c["document_id"] != doc_id
                ]
            return _FakeCursor(self)

        if upper.startswith("DELETE FROM DOCUMENTS") and "RETURNING RELATIVE_PATH" in upper:
            docs = self._state.setdefault("docs", {})
            target_synth = bool(params[0])
            keep_set = set(params[1]) if len(params) > 1 else set()
            deleted: list[dict[str, Any]] = []
            for did in list(docs.keys()):
                row = docs[did]
                if bool(row["is_synthetic"]) == target_synth and row["relative_path"] not in keep_set:
                    deleted.append({"relative_path": row["relative_path"]})
                    del docs[did]
                    self._state["chunks"] = [
                        c for c in self._state.get("chunks", []) if c["document_id"] != did
                    ]
            return _FakeCursor(self, deleted)

        if "FROM DOCUMENT_CHUNKS" in upper and upper.startswith("SELECT "):
            is_vector_query = "<=>" in upper
            if is_vector_query:
                query_vec = params[0].to_list() if isinstance(params[0], Vector) else list(params[0])
                str_filters = [p for p in params[1:-2] if isinstance(p, str)]
                text_filter = None
            else:
                query_vec = None
                if "PLAINTO_TSQUERY" in upper:
                    text_filter = str(params[0]).strip().lower()
                    str_filters = [p for p in params[1:-6] if isinstance(p, str)]
                else:
                    text_filter = None
                    str_filters = [p for p in params[:-1] if isinstance(p, str)]

            def _unescape_like(pat: str) -> str:
                return pat.strip("%").replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\").lower()

            topic_needle: str | None = None
            doc_needle: str | None = None
            f_idx = 0
            if "POLICY_TOPIC ILIKE" in upper and f_idx < len(str_filters):
                topic_needle = _unescape_like(str_filters[f_idx])
                f_idx += 1
            if "DOCUMENT_NAME ILIKE" in upper and f_idx < len(str_filters):
                doc_needle = _unescape_like(str_filters[f_idx])

            rows = []
            for chunk in self._state.get("chunks", []):
                if "IS_SYNTHETIC = FALSE" in upper and chunk["is_synthetic"]:
                    continue
                if topic_needle is not None and topic_needle not in (chunk.get("policy_topic") or "").lower():
                    continue
                if doc_needle is not None and doc_needle not in chunk["document_name"].lower():
                    continue

                row = dict(chunk)
                if is_vector_query and query_vec is not None:
                    c_vec = (
                        chunk["embedding"].to_list()
                        if isinstance(chunk["embedding"], Vector)
                        else list(chunk["embedding"])
                    )
                    cosine_sim = sum(a * b for a, b in zip(query_vec, c_vec))
                    row["relevance_score"] = max(0.0, min(1.0, cosine_sim))
                elif text_filter is not None:
                    hay = (
                        f"{chunk['document_name']} {chunk.get('policy_topic') or ''} "
                        f"{chunk['section']} {chunk['content']}"
                    ).lower()
                    words = [w for w in text_filter.split() if w]
                    matched_phrase = text_filter in hay
                    word_hits = sum(1 for w in words if w in hay) if words else 0
                    if not matched_phrase and word_hits == 0:
                        continue
                    rank = 0.85 if matched_phrase else round(min(0.8, word_hits / len(words)), 4)
                    row["relevance_score"] = rank
                else:
                    row["relevance_score"] = 0.75
                rows.append(row)

            rows.sort(key=lambda r: (-r["relevance_score"], r["document_id"], r["chunk_index"]))
            return _FakeCursor(self, rows)

        return _FakeCursor(self)


class _FakePool:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self.last_conn: _FakePgConnection | None = None

    @contextmanager
    def connection(self) -> Any:
        conn = _FakePgConnection(self._state)
        self.last_conn = conn
        yield conn


def _compliant_state() -> dict[str, Any]:
    return {
        "has_vector_ext": True,
        "tables": {
            "documents": {
                c: ("YES" if c in {"policy_topic", "page_count"} else "NO")
                for c in _REQUIRED_DOCUMENTS_COLUMNS
            },
            "document_chunks": {
                c: ("YES" if c in {"policy_topic", "page_number"} else "NO")
                for c in _REQUIRED_CHUNKS_COLUMNS
            },
        },
        "embedding_col_type": "vector(1536)",
        "fk_confdeltype": "c",
        "check_constraints": ["CHECK ((chunk_id ~ '^CHK-[0-9A-F]{32}$'::text))"],
        "has_hnsw_index": True,
        "docs": {},
        "chunks": [],
    }


def _unit_vec(index: int, dim: int = EMBEDDING_DIMENSIONS) -> list[float]:
    vec = [0.0] * dim
    vec[index] = 1.0
    return vec


class TestDDLAndSchemaPreflight:
    def test_schema_sql_contains_approved_constraints_nullable_topic_hnsw_and_1536(self) -> None:
        ddl = _DOC_SCHEMA_PATH.read_text(encoding="utf-8")
        assert "CREATE EXTENSION IF NOT EXISTS vector;" in ddl
        assert "policy_topic         TEXT NULL" in ddl
        assert "CHECK (embedding_dimensions = 1536)" in ddl
        assert "CHECK (chunk_id ~ '^CHK-[0-9A-F]{32}$')" in ddl
        assert "{32,}" not in ddl
        assert "REFERENCES documents(document_id) ON DELETE CASCADE" in ddl
        assert "embedding            vector(1536) NOT NULL" in ddl
        assert "USING hnsw (embedding vector_cosine_ops)" in ddl

    def test_preflight_detects_missing_ext_stale_columns_not_null_topic_wrong_dim_and_missing_hnsw(
        self,
    ) -> None:
        # 1. Missing pgvector extension
        s1 = _compliant_state()
        s1["has_vector_ext"] = False
        with pytest.raises(SchemaIncompatibleError, match="extension 'vector'"):
            verify_vector_schema(_FakePgConnection(s1))

        # 2. Existing pre-Stage-7B stale table missing pipeline_fingerprint/version (not updated by IF NOT EXISTS)
        s2 = _compliant_state()
        s2["tables_already_exist"] = True
        s2["tables"]["documents"].pop("pipeline_fingerprint")
        repo = AdminDocumentIngestionRepository(
            admin_dsn=_ADMIN_DSN,
            conn_factory=lambda *a, **k: _FakePgConnection(s2),
            register_vector_fn=lambda c: None,
        )
        with pytest.raises(SchemaIncompatibleError, match="pipeline_fingerprint"):
            repo.apply_schema(_DOC_SCHEMA_PATH)

        # 3. Non-nullable policy_topic rejected
        s3 = _compliant_state()
        s3["tables"]["documents"]["policy_topic"] = "NO"
        with pytest.raises(SchemaIncompatibleError, match="must be nullable"):
            verify_vector_schema(_FakePgConnection(s3))

        # 4. Wrong vector dimensions (e.g. vector(768)) rejected
        s4 = _compliant_state()
        s4["embedding_col_type"] = "vector(768)"
        with pytest.raises(SchemaIncompatibleError, match="vector\\(1536\\)"):
            verify_vector_schema(_FakePgConnection(s4))

        # 5. Missing CASCADE foreign key rejected
        s5 = _compliant_state()
        s5["fk_confdeltype"] = "a"
        with pytest.raises(SchemaIncompatibleError, match="ON DELETE CASCADE"):
            verify_vector_schema(_FakePgConnection(s5))

        # 6. Missing HNSW index rejected
        s6 = _compliant_state()
        s6["has_hnsw_index"] = False
        with pytest.raises(SchemaIncompatibleError, match="HNSW"):
            verify_vector_schema(_FakePgConnection(s6), require_hnsw_index=True)

        # 7. Legacy permissive {32,} chunk_id constraint rejected
        s7 = _compliant_state()
        s7["check_constraints"] = ["CHECK ((chunk_id ~ '^CHK-[0-9A-F]{32,}$'::text))"]
        with pytest.raises(SchemaIncompatibleError, match="chunk_id constraint"):
            verify_vector_schema(_FakePgConnection(s7))

        # 8. Missing chunk_id check constraint rejected
        s8 = _compliant_state()
        s8["check_constraints"] = []
        with pytest.raises(SchemaIncompatibleError, match="chunk_id constraint"):
            verify_vector_schema(_FakePgConnection(s8))

    def test_chunk_id_validation_accepts_32_upper_hex_and_rejects_31_33_and_lowercase(
        self,
    ) -> None:
        ddl = _DOC_SCHEMA_PATH.read_text(encoding="utf-8")
        pattern_match = re.search(r"CHECK \(chunk_id ~ '([^']+)'\)", ddl)
        assert pattern_match is not None
        sql_regex = re.compile(pattern_match.group(1))

        valid_id = "CHK-" + ("A1B2C3D4" * 4)
        invalid_31 = "CHK-" + ("A" * 31)
        invalid_33 = "CHK-" + ("A" * 33)
        invalid_lower = "CHK-" + ("a1b2c3d4" * 4)

        assert sql_regex.match(valid_id) is not None and CHUNK_ID_RE.match(valid_id) is not None
        for bad_id in (invalid_31, invalid_33, invalid_lower):
            assert sql_regex.match(bad_id) is None
            assert CHUNK_ID_RE.match(bad_id) is None
            with pytest.raises(ValidationError):
                DocumentChunk(
                    chunk_id=bad_id,
                    document_id="doc-1",
                    document_name="Doc.pdf",
                    relative_path="Doc.pdf",
                    chunk_index=0,
                    char_start=0,
                    char_end=10,
                    text="Sample text",
                    content_sha256="b" * 64,
                    source_citation="docs:Doc.pdf (Document) [" + bad_id + "]",
                )

        # Also verify repository defense-in-depth rejects tampered invalid chunk_id before SQL
        valid_chunk = DocumentChunk(
            chunk_id=valid_id,
            document_id="doc-1",
            document_name="Doc.pdf",
            relative_path="Doc.pdf",
            chunk_index=0,
            char_start=0,
            char_end=10,
            text="Sample text",
            content_sha256="b" * 64,
            source_citation=f"docs:Doc.pdf (Document) [{valid_id}]",
            is_synthetic=False,
        )
        state = _compliant_state()
        repo = AdminDocumentIngestionRepository(
            admin_dsn=_ADMIN_DSN,
            runtime_dsn=_READONLY_DSN,
            conn_factory=lambda *a, **k: _FakePgConnection(state),
            register_vector_fn=lambda c: None,
        )
        for bad_id in (invalid_31, invalid_33, invalid_lower):
            tampered = valid_chunk.model_copy(update={"chunk_id": bad_id})
            with pytest.raises(ValueError, match="CHK-<32 uppercase hex>"):
                repo.replace_document_and_chunks(
                    doc_record={
                        "document_id": "doc-1",
                        "document_name": "Doc.pdf",
                        "relative_path": "Doc.pdf",
                        "extension": ".pdf",
                        "policy_topic": None,
                        "file_sha256": "c" * 64,
                        "pipeline_fingerprint": "d" * 64,
                        "pipeline_version": "7b.1",
                        "chunk_size_chars": 900,
                        "chunk_overlap_chars": 150,
                        "size_bytes": 100,
                        "page_count": 1,
                        "embedding_model": "gemini-embedding-001",
                        "embedding_dimensions": 1536,
                        "is_synthetic": False,
                    },
                    chunks=[tampered],
                    embeddings=[_unit_vec(0)],
                )

    def test_apply_schema_and_provisioning_grant_select_only_on_document_tables(self) -> None:
        state: dict[str, Any] = {}
        conns: list[_FakePgConnection] = []

        def _factory(*_a: Any, **_k: Any) -> _FakePgConnection:
            c = _FakePgConnection(state)
            conns.append(c)
            return c

        repo = AdminDocumentIngestionRepository(
            admin_dsn=_ADMIN_DSN,
            runtime_dsn=_READONLY_DSN,
            conn_factory=_factory,
            register_vector_fn=lambda c: setattr(c, "vector_registered", True),
        )
        repo.apply_schema(_DOC_SCHEMA_PATH, readonly_role="intent_readonly")
        assert state["has_vector_ext"] is True
        assert state["embedding_col_type"] == "vector(1536)"
        assert any("GRANT SELECT ON TABLE" in g and "documents" in g for g in state["grants"])
        assert any("GRANT SELECT ON TABLE" in g and "document_chunks" in g for g in state["grants"])
        assert conns[0].vector_registered is True

        # Provisioning script with include_document_schema=True
        prov_state: dict[str, Any] = {"roles": {}}
        template = provision_database(
            admin_dsn=_ADMIN_DSN,
            readonly_role="intent_readonly",
            readonly_password="StrongReadOnlyPassword123!",
            include_document_schema=True,
            conn_factory=lambda *a, **k: _FakePgConnection(prov_state),
            register_vector_fn=lambda c: None,
        )
        assert "intent_readonly" in template
        assert any("document_chunks" in g and "GRANT SELECT" in g for g in prov_state["grants"])


class TestCredentialSeparationAndSecurityControls:
    def test_rejects_shared_roles_missing_tls_and_exposes_no_admin_dsn_in_mcp_runtime(
        self,
        tmp_path: Path,
    ) -> None:
        # Reject shared admin/runtime role in both repositories
        with pytest.raises(ValueError, match="distinct PostgreSQL roles"):
            AdminDocumentIngestionRepository(admin_dsn=_ADMIN_DSN, runtime_dsn=_ADMIN_DSN)
        with pytest.raises(ValueError, match="distinct PostgreSQL roles"):
            ReadOnlyDocumentVectorRepository(dsn=_READONLY_DSN, admin_dsn=_READONLY_DSN)

        shared_user = "postgresql://same_role:PassB123@db.neon.tech/neondb?sslmode=require"
        with pytest.raises(ValueError, match="distinct PostgreSQL roles"):
            ReadOnlyDocumentVectorRepository(
                dsn=shared_user,
                admin_dsn="postgresql://same_role:PassA123@db.neon.tech/neondb?sslmode=require",
            )

        # Reject remote host without TLS
        with pytest.raises(ValueError, match="TLS"):
            AdminDocumentIngestionRepository(
                admin_dsn="postgresql://neon_admin:Secret123@ep-test.aws.neon.tech/neondb"
            )

        # Verify runtime MCP configs never receive NEON_ADMIN_DATABASE_URL
        settings = Settings(
            _env_file=None,
            mcp_database_url=_READONLY_DSN,
            neon_admin_database_url=_ADMIN_DSN,
            mcp_api_base_url="https://api.example.com",
            mcp_api_allowed_hosts=["api.example.com"],
            mcp_docs_root_dir=str(tmp_path),
        )
        for cfg in build_mcp_server_configs(settings):
            env_keys = set(cfg.env.keys())
            assert "NEON_ADMIN_DATABASE_URL" not in env_keys
            for val in cfg.env.values():
                assert "SuperAdminSecretPass99" not in val.get_secret_value()


class TestAdminAndReadOnlyRepositories:
    def test_admin_atomic_replacement_advisory_lock_partition_and_rollback(self) -> None:
        state = _compliant_state()
        repo = AdminDocumentIngestionRepository(
            admin_dsn=_ADMIN_DSN,
            runtime_dsn=_READONLY_DSN,
            conn_factory=lambda *a, **k: _FakePgConnection(state),
            register_vector_fn=lambda c: None,
        )

        extracted = extract_document(
            raw_bytes=b"General handbook paragraph with two topics.",
            document_name="Handbook.md",
            relative_path="Handbook.md",
            is_synthetic=False,
        )
        chunks = chunk_document(extracted)
        doc_rec = {
            "document_id": extracted.document_id,
            "document_name": extracted.document_name,
            "relative_path": extracted.relative_path,
            "extension": extracted.extension,
            "policy_topic": extracted.policy_topic,  # Nullable None!
            "file_sha256": extracted.file_sha256,
            "pipeline_fingerprint": "f" * 64,
            "pipeline_version": "7b.1",
            "chunk_size_chars": 900,
            "chunk_overlap_chars": 150,
            "size_bytes": extracted.size_bytes,
            "page_count": extracted.page_count,
            "embedding_model": "gemini-embedding-001",
            "embedding_dimensions": 1536,
            "is_synthetic": False,
        }

        repo.replace_document_and_chunks(
            doc_record=doc_rec,
            chunks=chunks,
            embeddings=[_unit_vec(0)],
        )
        assert extracted.document_id in state["locks"]
        assert len(state["chunks"]) == 1
        assert state["docs"][extracted.document_id]["policy_topic"] is None

        # Reject 0 chunks, wrong dimension, or synthetic partition collision
        with pytest.raises(ValueError, match="zero chunks"):
            repo.replace_document_and_chunks(doc_record=doc_rec, chunks=[], embeddings=[])
        with pytest.raises(ValueError, match="1536"):
            repo.replace_document_and_chunks(doc_record=doc_rec, chunks=chunks, embeddings=[[1.0, 2.0]])

        # Simulate SQL failure mid-transaction on chunk insert -> rollback preserves prior version!
        state["fail_on_sql_substring"] = "INSERT INTO DOCUMENT_CHUNKS"
        new_doc_rec = {**doc_rec, "file_sha256": "e" * 64}
        with pytest.raises(DocumentVectorStoreError, match="Atomic document replacement failed"):
            repo.replace_document_and_chunks(
                doc_record=new_doc_rec,
                chunks=chunks,
                embeddings=[_unit_vec(1)],
            )
        state.pop("fail_on_sql_substring")
        assert state["docs"][extracted.document_id]["file_sha256"] == extracted.file_sha256
        assert len(state["chunks"]) == 1

    def test_readonly_repository_has_no_write_methods_blocks_non_select_and_ranks_similarity(
        self,
    ) -> None:
        # No write APIs exposed on runtime ReadOnlyDocumentVectorRepository
        for forbidden_attr in (
            "apply_schema",
            "replace_document_and_chunks",
            "prune_documents_by_paths",
            "delete_document",
            "insert_chunks",
        ):
            assert not hasattr(ReadOnlyDocumentVectorRepository, forbidden_attr)

        state = _compliant_state()
        admin_repo = AdminDocumentIngestionRepository(
            admin_dsn=_ADMIN_DSN,
            runtime_dsn=_READONLY_DSN,
            conn_factory=lambda *a, **k: _FakePgConnection(state),
            register_vector_fn=lambda c: None,
        )

        # Ingest 1 real doc and 1 synthetic doc into state
        real_doc = extract_document(
            raw_bytes=b"Topic: security policy\n\n## Section 1\nUse MFA everywhere.",
            document_name="Security.md",
            relative_path="real/Security.md",
            is_synthetic=False,
        )
        real_chunks = chunk_document(real_doc)
        admin_repo.replace_document_and_chunks(
            doc_record={
                "document_id": real_doc.document_id,
                "document_name": real_doc.document_name,
                "relative_path": real_doc.relative_path,
                "extension": real_doc.extension,
                "policy_topic": real_doc.policy_topic,
                "file_sha256": real_doc.file_sha256,
                "pipeline_fingerprint": "a" * 64,
                "pipeline_version": "7b.1",
                "chunk_size_chars": 900,
                "chunk_overlap_chars": 150,
                "size_bytes": real_doc.size_bytes,
                "page_count": None,
                "embedding_model": "gemini-embedding-001",
                "embedding_dimensions": 1536,
                "is_synthetic": False,
            },
            chunks=real_chunks,
            embeddings=[_unit_vec(0)],
        )

        synth_doc = extract_document(
            raw_bytes=b"General synthetic onboarding guide without topic.",
            document_name="Demo_Guide.md",
            relative_path="synthetic/Demo_Guide.md",
            is_synthetic=True,
        )
        synth_chunks = chunk_document(synth_doc)
        admin_repo.replace_document_and_chunks(
            doc_record={
                "document_id": synth_doc.document_id,
                "document_name": synth_doc.document_name,
                "relative_path": synth_doc.relative_path,
                "extension": synth_doc.extension,
                "policy_topic": None,
                "file_sha256": synth_doc.file_sha256,
                "pipeline_fingerprint": "b" * 64,
                "pipeline_version": "7b.1",
                "chunk_size_chars": 900,
                "chunk_overlap_chars": 150,
                "size_bytes": synth_doc.size_bytes,
                "page_count": None,
                "embedding_model": "gemini-embedding-001",
                "embedding_dimensions": 1536,
                "is_synthetic": True,
            },
            chunks=synth_chunks,
            embeddings=[_unit_vec(1)],
        )

        pool = _FakePool(state)
        ro_repo = ReadOnlyDocumentVectorRepository(pool=pool, admin_dsn=_ADMIN_DSN)
        ro_repo.verify_schema()

        # Blocks non-SELECT queries locally
        with pytest.raises(ValueError, match="SELECT queries only"):
            ro_repo._run_readonly_select("DELETE FROM documents", [])

        # Enforces SET TRANSACTION READ ONLY & real vs synthetic partitioning
        real_only_docs = ro_repo.list_documents(include_synthetic=False)
        assert [d["document_name"] for d in real_only_docs] == ["Security.md"]
        assert state["readonly_tx_count"] >= 2

        hits = ro_repo.search_similar_chunks(
            query_embedding=_unit_vec(0),
            top_k=5,
            include_synthetic=False,
        )
        assert len(hits) == 1
        rec = DocumentExcerptRecord.model_validate(hits[0])
        assert rec.document_name == "Security.md"
        assert rec.chunk_id == real_chunks[0].chunk_id
        assert rec.source_citation == real_chunks[0].source_citation
        assert rec.relevance_score == 1.0
        assert rec.is_synthetic is False

        # Topic filter with wildcard / traversal protection
        with pytest.raises(ValueError, match="prohibited"):
            ro_repo.search_similar_chunks(query_embedding=_unit_vec(0), document_name="../../secret.pdf")

        # Non-1536 query vector rejected
        with pytest.raises(ValueError, match="1536"):
            ro_repo.search_similar_chunks(query_embedding=[0.1, 0.2])

    def test_no_duplicate_count_tokens_calls_across_multi_batch_llm_service(self) -> None:
        counts = {"count": 0, "embed": 0}

        async def _count_tokens(*, model: str, contents: Any, config: Any = None) -> Any:
            del model, contents, config
            counts["count"] += 1
            return SimpleNamespace(total_tokens=100)

        async def _embed_content(*, model: str, contents: Any, config: Any = None) -> Any:
            del model, config
            counts["embed"] += 1
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=_unit_vec(idx % 5)) for idx, _ in enumerate(contents)]
            )

        fake_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(count_tokens=_count_tokens, embed_content=_embed_content)
            )
        )
        settings = Settings(
            _env_file=None,
            gemini_api_key="AIzaSyFakeKey1234567890",
            embedding_batch_size=2,
            llm_max_retries=0,
        )
        service = LLMService(GeminiProvider(settings, client=fake_client), settings)
        res = asyncio.run(
            service.embed_texts(["a", "b", "c", "d", "e"], task_type="RETRIEVAL_DOCUMENT")
        )
        assert len(res.embeddings) == 5
        assert counts["count"] == 5  # Exactly 1 count_tokens call per input (never duplicated per batch)
        assert counts["embed"] == 3  # ceil(5 / 2) batches


@pytest.mark.integration
def test_live_neon_pgvector_schema_and_readonly_search() -> None:
    admin_dsn = os.environ.get("NEON_ADMIN_DATABASE_URL", "").strip()
    readonly_dsn = os.environ.get("MCP_DATABASE_URL", "").strip()
    if not admin_dsn or not readonly_dsn:
        pytest.skip("NEON_ADMIN_DATABASE_URL and MCP_DATABASE_URL are required for live Neon pgvector tests.")

    admin_repo = AdminDocumentIngestionRepository(admin_dsn=admin_dsn, runtime_dsn=readonly_dsn)
    admin_repo.apply_schema(_DOC_SCHEMA_PATH)

    ro_repo = ReadOnlyDocumentVectorRepository(dsn=readonly_dsn, admin_dsn=admin_dsn)
    ro_repo.open()
    try:
        ro_repo.verify_schema()
        _ = ro_repo.list_documents(include_synthetic=True)
    finally:
        ro_repo.close()
