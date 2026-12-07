"""Read-only Document MCP server operating within an explicitly configured repository.

Security and scope guarantees:
- Exposes ONLY `doc_search_documents` and `doc_list_documents` (no filesystem paths, no writes).
- Confines all file reads strictly inside canonicalized `MCP_DOCS_ROOT_DIR`.
- Rejects path traversal tokens (`..`, `/`, `\\`, `:`, NUL) and refuses symlinks/junctions.
- Rejects `NEON_ADMIN_DATABASE_URL` if present; optional pgvector hybrid retrieval uses
  `ReadOnlyDocumentVectorRepository` (`MCP_DATABASE_URL` SELECT-only) and
  `DocumentQueryEmbedder` (guardrails + Gemini 2000-token preflight).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mcp import types
from mcp.server.lowlevel.server import HandlerEntry
from mcp.server.mcpserver import MCPServer

from app.config import Settings
from app.guardrails.exceptions import GuardrailEmbeddingBlockedError
from app.llm.exceptions import LLMConfigurationError
from app.retrieval.chunker import chunk_document
from app.retrieval.schemas import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    DocumentChunk,
    DocumentExtractionError,
)
from app.retrieval.vector_store import ReadOnlyDocumentVectorRepository
from app.skills.schemas import DocumentExcerptRecord

if TYPE_CHECKING:
    from app.retrieval.query_embedder import DocumentQueryEmbedder

_ALLOWED_EXTENSIONS = ALLOWED_DOCUMENT_EXTENSIONS
_MAX_FILTER_LENGTH = 200
_MAX_EXCERPT_CHARS = 900


@dataclass(frozen=True, slots=True)
class _IndexedDocument:
    document_id: str
    document_name: str
    relative_path: str
    policy_topic: str | None
    size_bytes: int
    extension: str
    page_count: int | None
    chunks: tuple[DocumentChunk, ...]
    is_synthetic: bool = True


def _is_reparse_or_symlink_stat(st: os.stat_result) -> bool:
    """Return True if stat metadata indicates a POSIX symlink or Windows reparse point."""
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(reparse_attr and (file_attrs & reparse_attr))


def _verify_parent_chain_non_symlink(entry_path: Path, root: Path) -> bool:
    """Verify every directory component from `entry_path.parent` up to `root` is non-symlink."""
    try:
        rel = entry_path.relative_to(root)
    except ValueError:
        return False

    cur = root
    if _is_reparse_or_symlink_stat(os.lstat(cur)):
        return False
    for part in rel.parts[:-1]:
        cur = cur / part
        st = os.lstat(cur)
        if _is_reparse_or_symlink_stat(st) or not stat.S_ISDIR(st.st_mode):
            return False
    return True


def _safe_open_and_read_file(
    entry_path: Path,
    root: Path,
    max_file_bytes: int,
) -> bytes | None:
    """Open and read a sandboxed file using O_NOFOLLOW (where supported) and fstat verification."""
    try:
        if not _verify_parent_chain_non_symlink(entry_path, root):
            return None
        lstat_before = os.lstat(entry_path)
    except OSError:
        return None

    if _is_reparse_or_symlink_stat(lstat_before) or not stat.S_ISREG(lstat_before.st_mode):
        return None
    if lstat_before.st_size <= 0 or lstat_before.st_size > max_file_bytes:
        return None

    open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    try:
        # Step-by-step dir_fd traversal on POSIX eliminates intermediate directory swap races.
        if (
            os.open in os.supports_dir_fd
            and hasattr(os, "O_NOFOLLOW")
            and hasattr(os, "O_DIRECTORY")
        ):
            rel_parts = entry_path.relative_to(root).parts
            cur_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for dir_part in rel_parts[:-1]:
                    next_fd = os.open(
                        dir_part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=cur_fd,
                    )
                    os.close(cur_fd)
                    cur_fd = next_fd
                fd = os.open(rel_parts[-1], open_flags, dir_fd=cur_fd)
            finally:
                os.close(cur_fd)
        else:
            fd = os.open(entry_path, open_flags)

        fd_stat = os.fstat(fd)
        if not stat.S_ISREG(fd_stat.st_mode):
            return None
        if fd_stat.st_size <= 0 or fd_stat.st_size > max_file_bytes:
            return None
        if fd_stat.st_ino and (
            fd_stat.st_dev != lstat_before.st_dev or fd_stat.st_ino != lstat_before.st_ino
        ):
            return None

        # Post-open lstat detects Windows symlink/reparse swaps lacking kernel O_NOFOLLOW.
        lstat_after = os.lstat(entry_path)
        if _is_reparse_or_symlink_stat(lstat_after) or not stat.S_ISREG(lstat_after.st_mode):
            return None
        if lstat_after.st_ino and (
            lstat_after.st_dev != fd_stat.st_dev or lstat_after.st_ino != fd_stat.st_ino
        ):
            return None

        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw_bytes = stream.read(max_file_bytes + 1)
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    if not raw_bytes or len(raw_bytes) > max_file_bytes:
        return None
    return raw_bytes


def validate_docs_root_dir(root_dir: str | Path) -> Path:
    """Validate and canonicalize the configured read-only document repository root."""
    raw = str(root_dir).strip()
    if not raw:
        raise ValueError("MCP_DOCS_ROOT_DIR must be configured and non-empty.")

    candidate = Path(raw)
    if candidate.is_symlink():
        raise ValueError("MCP_DOCS_ROOT_DIR must not be a symbolic link.")
    if not candidate.exists():
        raise ValueError(f"MCP_DOCS_ROOT_DIR does not exist: '{raw}'.")

    resolved = candidate.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"MCP_DOCS_ROOT_DIR must point to a directory: '{raw}'.")
    return resolved


def _normalize_doc_filter(
    value: str | None,
    field_name: str,
    *,
    forbid_paths: bool = False,
) -> str | None:
    """Validate and normalize optional document query filters."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Parameter '{field_name}' must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_FILTER_LENGTH:
        raise ValueError(f"Parameter '{field_name}' exceeds {_MAX_FILTER_LENGTH} characters.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Parameter '{field_name}' contains invalid control characters.")

    if forbid_paths:
        if any(token in cleaned for token in ("..", "/", "\\", ":", "\x00")):
            raise ValueError(
                f"Invalid '{field_name}': path separators, drive letters, and traversal sequences are prohibited."
            )
    return cleaned


def _score_lexical_fields(
    *,
    document_name: str,
    policy_topic: str | None,
    section: str,
    text: str,
    topic_lower: str | None,
    doc_lower: str | None,
    query_lower: str | None,
    query_words: list[str],
) -> tuple[float, bool]:
    """Compute bounded [0.0, 1.0] lexical relevance and whether document_name matched."""
    doc_match = doc_lower is not None and doc_lower in document_name.lower()
    if doc_lower is not None and not doc_match:
        return 0.0, False

    haystack = f"{document_name} {policy_topic or ''} {section} {text}".lower()
    topic_str = (policy_topic or "").lower()
    score = 0.0
    if doc_match:
        score += 0.45

    if topic_lower:
        if topic_str and topic_lower in topic_str:
            score += 0.55
        elif topic_lower in haystack:
            score += 0.35

    if query_lower:
        if query_lower in haystack:
            score += 0.50
        elif query_words:
            hits = sum(1 for word in query_words if word in haystack)
            if hits > 0:
                score += 0.40 * (hits / len(query_words))

    if (topic_lower or query_lower) and score < 0.35 and not doc_match:
        return 0.0, doc_match
    if doc_match and (topic_lower or query_lower) and score <= 0.45:
        return 0.0, doc_match

    return round(min(1.0, max(0.0, score)), 4), doc_match


class DocumentRepositoryExecutor:
    """Safely lists and searches documents via sandbox files and optional read-only pgvector."""

    def __init__(
        self,
        *,
        root_dir: str | Path,
        max_file_bytes: int = 262_144,
        max_files: int = 100,
        max_excerpts: int = 10,
        max_pages: int = 100,
        chunk_size: int = 900,
        chunk_overlap: int = 150,
        is_synthetic: bool = True,
        vector_repo: ReadOnlyDocumentVectorRepository | None = None,
        query_embedder: DocumentQueryEmbedder | None = None,
        embedder_factory: Callable[[], DocumentQueryEmbedder] | None = None,
        include_synthetic: bool = True,
        vector_top_k: int = 25,
        semantic_weight: float = 0.70,
        lexical_weight: float = 0.30,
        on_close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not 1024 <= int(max_file_bytes) <= 10_485_760:
            raise ValueError("max_file_bytes must be between 1024 and 10485760.")
        if not 1 <= int(max_files) <= 500:
            raise ValueError("max_files must be between 1 and 500.")
        if not 1 <= int(max_excerpts) <= 50:
            raise ValueError("max_excerpts must be between 1 and 50.")
        if not 1 <= int(max_pages) <= 500:
            raise ValueError("max_pages must be between 1 and 500.")
        if not 200 <= int(chunk_size) <= 4000:
            raise ValueError("chunk_size must be between 200 and 4000.")
        if not 0 <= int(chunk_overlap) < int(chunk_size):
            raise ValueError("chunk_overlap must be between 0 and chunk_size - 1.")
        if float(semantic_weight) < 0.0 or float(lexical_weight) < 0.0 or (
            float(semantic_weight) + float(lexical_weight)
        ) <= 0.0:
            raise ValueError("semantic_weight and lexical_weight must be non-negative with positive sum.")

        self._root = validate_docs_root_dir(root_dir)
        self._max_file_bytes = int(max_file_bytes)
        self._max_files = int(max_files)
        self._max_excerpts = int(max_excerpts)
        self._max_pages = int(max_pages)
        self._chunk_size = int(chunk_size)
        self._chunk_overlap = int(chunk_overlap)
        self._is_synthetic = bool(is_synthetic)
        self._vector_repo = vector_repo
        self._query_embedder = query_embedder
        self._embedder_factory = embedder_factory
        self._embedder_lock: asyncio.Lock | None = None
        self._include_synthetic = bool(include_synthetic)
        self._vector_top_k = max(1, min(100, int(vector_top_k)))
        total_w = float(semantic_weight) + float(lexical_weight)
        self._semantic_weight = float(semantic_weight) / total_w
        self._lexical_weight = float(lexical_weight) / total_w
        self._on_close = on_close

    def open(self) -> None:
        """Open optional read-only pgvector repository pool cleanly without blocking."""
        if self._vector_repo is not None:
            self._vector_repo.open()

    def check_ready(self) -> Literal["ok", "not_ready", "unavailable"]:
        """Check document vector pool readiness if pgvector mode is active."""
        if self._vector_repo is None:
            return "ok"
        check_fn = getattr(self._vector_repo, "check_ready", None)
        if callable(check_fn):
            return check_fn()
        return "ok"

    async def aclose(self) -> None:
        """Release read-only vector pool and embedding client resources cleanly."""
        if self._vector_repo is not None:
            await asyncio.to_thread(self._vector_repo.close)
        if self._on_close is not None:
            await self._on_close()

    async def _ensure_query_embedder(self) -> DocumentQueryEmbedder | None:
        """Lazily construct the query embedder (deferring Gemini SDK import off startup)."""
        if self._query_embedder is not None:
            return self._query_embedder
        if self._embedder_factory is None:
            return None
        if self._embedder_lock is None:
            self._embedder_lock = asyncio.Lock()
        async with self._embedder_lock:
            if self._query_embedder is None:
                self._query_embedder = await asyncio.to_thread(self._embedder_factory)
        return self._query_embedder

    def _scan_repository(self) -> list[_IndexedDocument]:
        """Walk the configured root without following symlinks and enforce extension/size bounds."""
        docs: list[_IndexedDocument] = []
        pending_dirs: list[Path] = [self._root]

        while pending_dirs and len(docs) < self._max_files:
            current_dir = pending_dirs.pop(0)
            try:
                entries = sorted(os.scandir(current_dir), key=lambda e: e.name)
            except OSError:
                continue

            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_symlink():
                    # Never follow symlinks inside or out of the sandbox.
                    continue

                entry_path = Path(entry.path)
                try:
                    resolved = entry_path.resolve(strict=True)
                except OSError:
                    continue

                if not resolved.is_relative_to(self._root):
                    continue
                if os.path.commonpath([str(self._root), str(resolved)]) != str(self._root):
                    continue

                if entry.is_dir(follow_symlinks=False):
                    pending_dirs.append(resolved)
                    continue

                if not entry.is_file(follow_symlinks=False):
                    continue

                ext = resolved.suffix.lower()
                if ext not in _ALLOWED_EXTENSIONS:
                    continue

                raw_bytes = _safe_open_and_read_file(entry_path, self._root, self._max_file_bytes)
                if raw_bytes is None:
                    continue

                rel_posix = resolved.relative_to(self._root).as_posix()
                try:
                    from app.retrieval.extractors import extract_document

                    extracted = extract_document(
                        raw_bytes=raw_bytes,
                        document_name=resolved.name,
                        relative_path=rel_posix,
                        max_file_bytes=self._max_file_bytes,
                        max_pages=self._max_pages,
                        is_synthetic=self._is_synthetic,
                    )
                    chunks = chunk_document(
                        extracted,
                        chunk_size=self._chunk_size,
                        chunk_overlap=self._chunk_overlap,
                    )
                except DocumentExtractionError:
                    continue

                if not chunks:
                    continue

                docs.append(
                    _IndexedDocument(
                        document_id=extracted.document_id,
                        document_name=extracted.document_name,
                        relative_path=extracted.relative_path,
                        policy_topic=extracted.policy_topic,
                        size_bytes=extracted.size_bytes,
                        extension=extracted.extension,
                        page_count=extracted.page_count,
                        chunks=tuple(chunks),
                        is_synthetic=extracted.is_synthetic,
                    )
                )
                if len(docs) >= self._max_files:
                    break

        docs.sort(key=lambda d: d.relative_path)
        return docs

    @staticmethod
    def _build_excerpt_record(
        doc: _IndexedDocument,
        chunk: DocumentChunk,
        relevance_score: float,
    ) -> DocumentExcerptRecord:
        return DocumentExcerptRecord(
            document_name=doc.document_name,
            relative_path=doc.relative_path,
            section=chunk.section,
            policy_topic=doc.policy_topic,
            excerpt=chunk.text[:_MAX_EXCERPT_CHARS],
            relevance_score=relevance_score,
            is_synthetic=doc.is_synthetic,
            document_id=doc.document_id,
            chunk_id=chunk.chunk_id,
            chunk_index=chunk.chunk_index,
            page_number=chunk.page_number,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            source_citation=chunk.source_citation,
            content_sha256=chunk.content_sha256,
        )

    def _resolve_include_synthetic(self, requested: bool | None) -> bool:
        if requested is True and not self._include_synthetic:
            raise ValueError("Synthetic document retrieval is disabled by server policy.")
        if requested is None:
            return self._include_synthetic
        return bool(requested) and self._include_synthetic

    def _resolve_top_k(self, top_k: int | None) -> int:
        if top_k is None:
            return self._max_excerpts
        if not 1 <= int(top_k) <= self._max_excerpts:
            raise ValueError(f"top_k must be between 1 and {self._max_excerpts}.")
        return int(top_k)

    def list_documents(self, *, include_synthetic: bool | None = None) -> dict[str, Any]:
        """List approved documents available within pgvector or local read-only repository."""
        effective_synth = self._resolve_include_synthetic(include_synthetic)
        if self._vector_repo is not None:
            docs = self._vector_repo.list_documents(include_synthetic=effective_synth)
            return {
                "documents": docs,
                "count": len(docs),
                "source": "pgvector_document_repo",
            }

        indexed = [
            doc
            for doc in self._scan_repository()
            if effective_synth or not doc.is_synthetic
        ]
        items = [
            {
                "document_id": doc.document_id,
                "document_name": doc.document_name,
                "relative_path": doc.relative_path,
                "policy_topic": doc.policy_topic,
                "section_count": len({chunk.section for chunk in doc.chunks}),
                "chunk_count": len(doc.chunks),
                "page_count": doc.page_count,
                "size_bytes": doc.size_bytes,
                "extension": doc.extension,
                "is_synthetic": doc.is_synthetic,
            }
            for doc in indexed
        ]
        return {
            "documents": items,
            "count": len(items),
            "source": "local_document_repo",
        }

    def _search_lexical_candidates(
        self,
        *,
        topic_q: str | None,
        doc_q: str | None,
        text_q: str | None,
        include_synthetic: bool,
    ) -> list[tuple[float, str, DocumentExcerptRecord]]:
        indexed = [
            doc
            for doc in self._scan_repository()
            if include_synthetic or not doc.is_synthetic
        ]
        if not topic_q and not doc_q and not text_q:
            return [
                (
                    0.85,
                    doc.relative_path,
                    self._build_excerpt_record(doc, doc.chunks[0], 0.85),
                )
                for doc in indexed
            ]

        scored: list[tuple[float, str, DocumentExcerptRecord]] = []
        topic_lower = topic_q.lower() if topic_q else None
        doc_lower = doc_q.lower() if doc_q else None
        query_lower = text_q.lower() if text_q else None
        query_words = [w for w in (query_lower or "").split() if len(w) > 2]

        for doc in indexed:
            for chunk in doc.chunks:
                score, _ = _score_lexical_fields(
                    document_name=doc.document_name,
                    policy_topic=doc.policy_topic,
                    section=chunk.section,
                    text=chunk.text,
                    topic_lower=topic_lower,
                    doc_lower=doc_lower,
                    query_lower=query_lower,
                    query_words=query_words,
                )
                if score <= 0.0:
                    continue
                record = self._build_excerpt_record(doc, chunk, round(score, 2))
                scored.append(
                    (
                        round(score, 2),
                        f"{doc.relative_path}:{chunk.chunk_index:06d}:{chunk.section}",
                        record,
                    )
                )

        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored

    def search_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> dict[str, Any]:
        """Search local approved repository chunks synchronously and return grounded excerpts."""
        topic_q = _normalize_doc_filter(policy_topic, "policy_topic")
        doc_q = _normalize_doc_filter(document_name, "document_name", forbid_paths=True)
        text_q = _normalize_doc_filter(search_query, "search_query")
        effective_synth = self._resolve_include_synthetic(include_synthetic)
        limit = self._resolve_top_k(top_k)

        scored = self._search_lexical_candidates(
            topic_q=topic_q,
            doc_q=doc_q,
            text_q=text_q,
            include_synthetic=effective_synth,
        )
        excerpts = [item[2].model_dump(mode="json") for item in scored[:limit]]
        return {
            "excerpts": excerpts,
            "count": len(excerpts),
            "source": "local_document_repo",
        }

    async def asearch_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> dict[str, Any]:
        """Execute hybrid vector + DB/sandbox lexical search when pgvector is active."""
        topic_q = _normalize_doc_filter(policy_topic, "policy_topic")
        doc_q = _normalize_doc_filter(document_name, "document_name", forbid_paths=True)
        text_q = _normalize_doc_filter(search_query, "search_query")
        effective_synth = self._resolve_include_synthetic(include_synthetic)
        limit = self._resolve_top_k(top_k)

        if self._vector_repo is None:
            return await asyncio.to_thread(
                self.search_documents,
                policy_topic=topic_q,
                document_name=doc_q,
                search_query=text_q,
                top_k=limit,
                include_synthetic=effective_synth,
            )

        safe_query = text_q
        safe_topic = topic_q
        vector_records: list[DocumentExcerptRecord] = []

        if text_q or topic_q:
            embedder = await self._ensure_query_embedder()
            if embedder is None:
                raise ValueError(
                    "DocumentQueryEmbedder is required for pgvector semantic/hybrid retrieval."
                )
            try:
                embedded = await embedder.embed_query(
                    search_query=text_q,
                    policy_topic=topic_q,
                )
            except GuardrailEmbeddingBlockedError as exc:
                raise ValueError(exc.message) from exc

            safe_query = embedded.sanitized_search_query
            safe_topic = embedded.sanitized_policy_topic
            vector_records = await asyncio.to_thread(
                self._vector_repo.search_similar_chunks,
                query_embedding=embedded.embedding,
                top_k=self._vector_top_k,
                policy_topic=safe_topic,
                document_name=doc_q,
                include_synthetic=effective_synth,
            )

        # Run DB-backed lexical retrieval across the full indexed document_chunks corpus,
        # not only files present under local MCP_DOCS_ROOT_DIR.
        db_lexical_records = await asyncio.to_thread(
            self._vector_repo.search_lexical_chunks,
            search_query=safe_query,
            policy_topic=safe_topic,
            document_name=doc_q,
            top_k=self._vector_top_k,
            include_synthetic=effective_synth,
        )

        topic_lower = safe_topic.lower() if safe_topic else None
        doc_lower = doc_q.lower() if doc_q else None
        query_lower = safe_query.lower() if safe_query else None
        query_words = [w for w in (query_lower or "").split() if len(w) > 2]

        local_candidates = await asyncio.to_thread(
            self._search_lexical_candidates,
            topic_q=safe_topic,
            doc_q=doc_q,
            text_q=safe_query,
            include_synthetic=effective_synth,
        )

        def _rec_key(rec: DocumentExcerptRecord) -> str:
            return rec.chunk_id or (
                f"{rec.relative_path or rec.document_name}:{rec.section}:{rec.chunk_index or 0}"
            )

        sem_scores: dict[str, float] = {}
        lex_scores: dict[str, float] = {}
        records_by_key: dict[str, DocumentExcerptRecord] = {}

        # 1. Seed optional local sandbox candidates first (indexed DB records take precedence on key)
        for local_score, _sort_key, lex_rec in local_candidates:
            key = _rec_key(lex_rec)
            sem_scores[key] = 0.0
            lex_scores[key] = max(lex_scores.get(key, 0.0), float(local_score))
            records_by_key[key] = lex_rec

        # 2. Merge DB-backed lexical matches from the full indexed pgvector corpus
        for db_rec in db_lexical_records:
            key = _rec_key(db_rec)
            field_lex, _ = _score_lexical_fields(
                document_name=db_rec.document_name,
                policy_topic=db_rec.policy_topic,
                section=db_rec.section,
                text=db_rec.excerpt,
                topic_lower=topic_lower,
                doc_lower=doc_lower,
                query_lower=query_lower,
                query_words=query_words,
            )
            combined_lex = max(float(db_rec.relevance_score), field_lex)
            if not safe_query and not safe_topic:
                # Document-name-only or broad listing query in pgvector mode
                combined_lex = max(combined_lex, 0.75)
            sem_scores.setdefault(key, 0.0)
            lex_scores[key] = max(lex_scores.get(key, 0.0), combined_lex)
            records_by_key[key] = db_rec

        # 3. Merge pgvector cosine similarity matches
        for vec_rec in vector_records:
            key = _rec_key(vec_rec)
            sem_scores[key] = float(vec_rec.relevance_score)
            field_lex, _ = _score_lexical_fields(
                document_name=vec_rec.document_name,
                policy_topic=vec_rec.policy_topic,
                section=vec_rec.section,
                text=vec_rec.excerpt,
                topic_lower=topic_lower,
                doc_lower=doc_lower,
                query_lower=query_lower,
                query_words=query_words,
            )
            lex_scores[key] = max(lex_scores.get(key, 0.0), field_lex)
            records_by_key[key] = vec_rec

        # 4. Hybrid fusion across all candidates (DB semantic + DB lexical + local lexical)
        fused: list[tuple[float, DocumentExcerptRecord]] = []
        for key, rec in records_by_key.items():
            s_score = sem_scores.get(key, 0.0)
            l_score = lex_scores.get(key, 0.0)
            if not safe_query and not safe_topic and s_score == 0.0:
                hybrid_score = round(min(1.0, max(0.0, l_score)), 4)
            else:
                hybrid_score = round(
                    min(
                        1.0,
                        max(0.0, self._semantic_weight * s_score + self._lexical_weight * l_score),
                    ),
                    4,
                )
            if hybrid_score <= 0.0:
                continue
            fused.append((hybrid_score, rec.model_copy(update={"relevance_score": hybrid_score})))

        fused.sort(
            key=lambda item: (
                -item[0],
                item[1].relative_path or item[1].document_name,
                item[1].chunk_index or 0,
            )
        )
        excerpts = [rec.model_dump(mode="json") for _score, rec in fused[:limit]]
        return {
            "excerpts": excerpts,
            "count": len(excerpts),
            "source": "pgvector_hybrid_document_repo",
        }


def create_document_mcp_server(executor: DocumentRepositoryExecutor) -> MCPServer:
    """Create and configure the read-only `document_server` MCPServer instance."""

    @asynccontextmanager
    async def _lifespan(_server: MCPServer) -> AsyncIterator[None]:
        await asyncio.to_thread(executor.open)
        try:
            yield
        finally:
            await executor.aclose()

    mcp = MCPServer("document_server", lifespan=_lifespan, log_level="WARNING")

    orig_read_resource = mcp._lowlevel_server._request_handlers.get("resources/read")

    async def _internal_read_resource(ctx: Any, params: types.ReadResourceRequestParams) -> Any:
        if str(params.uri) == "internal://readiness/pool":
            state = await asyncio.to_thread(executor.check_ready)
            return types.ReadResourceResult(
                contents=[
                    types.TextResourceContents(
                        uri=str(params.uri),
                        mimeType="application/json",
                        text=json.dumps({"status": state}),
                    )
                ]
            )
        if orig_read_resource is not None:
            return await orig_read_resource.handler(ctx, params)
        return types.ReadResourceResult(contents=[])

    mcp._lowlevel_server._request_handlers["resources/read"] = HandlerEntry(
        types.ReadResourceRequestParams,
        _internal_read_resource,
    )

    @mcp.tool()
    async def doc_list_documents(include_synthetic: bool | None = None) -> dict[str, Any]:
        """List approved documents within the configured read-only policy repository."""
        return await asyncio.to_thread(
            executor.list_documents,
            include_synthetic=include_synthetic,
        )

    @mcp.tool()
    async def doc_search_documents(
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> dict[str, Any]:
        """Search approved repository documents using hybrid vector/lexical retrieval."""
        return await executor.asearch_documents(
            policy_topic=policy_topic,
            document_name=document_name,
            search_query=search_query,
            top_k=top_k,
            include_synthetic=include_synthetic,
        )

    return mcp


def build_document_executor_from_env() -> DocumentRepositoryExecutor:
    """Build DocumentRepositoryExecutor strictly from validated runtime environment variables."""
    if os.environ.get("NEON_ADMIN_DATABASE_URL"):
        raise ValueError(
            "NEON_ADMIN_DATABASE_URL is strictly for offline administration and must never reach document_server."
        )

    default_root = Path(__file__).resolve().parents[3] / "data" / "documents"
    root_dir = os.environ.get("MCP_DOCS_ROOT_DIR", str(default_root))
    max_file_bytes = int(os.environ.get("MCP_DOCS_MAX_FILE_BYTES", "262144"))
    max_excerpts = int(os.environ.get("MCP_DOCS_MAX_EXCERPTS", "10"))
    max_pages = int(os.environ.get("MCP_DOCS_MAX_PAGES", "100"))
    chunk_size = int(os.environ.get("RETRIEVAL_CHUNK_SIZE_CHARS", "900"))
    chunk_overlap = int(os.environ.get("RETRIEVAL_CHUNK_OVERLAP_CHARS", "150"))
    include_synthetic = os.environ.get("MCP_DOCS_INCLUDE_SYNTHETIC", "true").strip().lower() != "false"
    vector_top_k = int(os.environ.get("MCP_DOCS_VECTOR_TOP_K", "25"))
    semantic_weight = float(os.environ.get("RETRIEVAL_SEMANTIC_WEIGHT", "0.70"))
    lexical_weight = float(os.environ.get("RETRIEVAL_LEXICAL_WEIGHT", "0.30"))
    vector_enabled = os.environ.get("MCP_DOCS_VECTOR_ENABLED", "false").strip().lower() == "true"

    vector_repo: ReadOnlyDocumentVectorRepository | None = None
    query_embedder: DocumentQueryEmbedder | None = None
    embedder_factory: Callable[[], DocumentQueryEmbedder] | None = None
    on_close: Callable[[], Awaitable[None]] | None = None

    if vector_enabled:
        dsn = os.environ.get("MCP_DATABASE_URL", "")
        statement_timeout_ms = int(os.environ.get("MCP_DB_STATEMENT_TIMEOUT_MS", "5000"))
        min_size = int(os.environ.get("MCP_DB_POOL_MIN_SIZE", "1"))
        max_size = int(os.environ.get("MCP_DB_POOL_MAX_SIZE", "5"))
        acquire_timeout_seconds = float(
            os.environ.get("MCP_DB_ACQUIRE_TIMEOUT_SECONDS", "10.0")
        )
        vector_repo = ReadOnlyDocumentVectorRepository(
            dsn=dsn,
            statement_timeout_ms=statement_timeout_ms,
            candidate_limit=vector_top_k,
            min_size=min_size,
            max_size=max_size,
            acquire_timeout_seconds=acquire_timeout_seconds,
        )
        subprocess_settings = Settings(
            _env_file=None,
            gemini_api_key=os.environ.get("GEMINI_API_KEY"),
            embedding_model=os.environ.get("EMBEDDING_MODEL", "gemini-embedding-001"),
            llm_timeout_seconds=float(os.environ.get("LLM_TIMEOUT_SECONDS", "30.0")),
            llm_max_retries=int(os.environ.get("LLM_MAX_RETRIES", "2")),
            llm_retry_on_rate_limit=(
                os.environ.get("LLM_RETRY_ON_RATE_LIMIT", "true").strip().lower() == "true"
            ),
            llm_retry_base_delay_seconds=float(
                os.environ.get("LLM_RETRY_BASE_DELAY_SECONDS", "0.5")
            ),
            llm_retry_max_delay_seconds=float(
                os.environ.get("LLM_RETRY_MAX_DELAY_SECONDS", "8.0")
            ),
            llm_operation_limiter_enabled=(
                os.environ.get("LLM_OPERATION_LIMITER_ENABLED", "false").strip().lower() == "true"
            ),
            llm_embedding_rpm=int(os.environ.get("LLM_EMBEDDING_RPM", "20")),
            max_concurrent_llm_requests=int(
                os.environ.get("MAX_CONCURRENT_LLM_REQUESTS", "12")
            ),
            guardrails_fail_closed=os.environ.get("GUARDRAILS_FAIL_CLOSED", "true").strip().lower() == "true",
        )
        if (
            subprocess_settings.gemini_api_key is None
            or not subprocess_settings.gemini_api_key.get_secret_value().strip()
        ):
            raise LLMConfigurationError(
                "GEMINI_API_KEY is required when MCP_DOCS_VECTOR_ENABLED is true.",
                provider="gemini",
            )

        lazy_state: dict[str, Any] = {"llm_service": None}

        def _build_query_embedder() -> DocumentQueryEmbedder:
            from app.guardrails.service import create_guardrails_service
            from app.llm.providers.gemini import GeminiProvider
            from app.retrieval.query_embedder import DocumentQueryEmbedder
            from app.services.llm_service import LLMService

            guardrails = create_guardrails_service(subprocess_settings)
            llm_service = LLMService(
                provider=GeminiProvider(subprocess_settings),
                settings=subprocess_settings,
            )
            lazy_state["llm_service"] = llm_service
            return DocumentQueryEmbedder(
                llm_service=llm_service,
                guardrails=guardrails,
            )

        async def _close_lazy_embedder() -> None:
            llm_svc = lazy_state.get("llm_service")
            if llm_svc is not None:
                lazy_state["llm_service"] = None
                await llm_svc.aclose()

        embedder_factory = _build_query_embedder
        on_close = _close_lazy_embedder

    return DocumentRepositoryExecutor(
        root_dir=root_dir,
        max_file_bytes=max_file_bytes,
        max_excerpts=max_excerpts,
        max_pages=max_pages,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        vector_repo=vector_repo,
        query_embedder=query_embedder,
        embedder_factory=embedder_factory,
        include_synthetic=include_synthetic,
        vector_top_k=vector_top_k,
        semantic_weight=semantic_weight,
        lexical_weight=lexical_weight,
        on_close=on_close,
    )


def main() -> None:
    """Entrypoint for running the read-only Document MCP server over stdio."""
    from app.utils.logging import configure_mcp_subprocess_logging

    configure_mcp_subprocess_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    executor = build_document_executor_from_env()
    server = create_document_mcp_server(executor)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
