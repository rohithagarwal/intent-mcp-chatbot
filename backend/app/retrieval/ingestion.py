"""Stage 7B-3 offline document ingestion pipeline: scanning, fingerprinting, renames, pruning, and atomic replacement."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.config import EMBEDDING_DIMENSIONS, EMBEDDING_MAX_INPUT_TOKENS, Settings
from app.mcp.servers.document_server import (
    _is_reparse_or_symlink_stat,
    _safe_open_and_read_file,
    _verify_parent_chain_non_symlink,
    validate_docs_root_dir,
)
from app.retrieval.chunker import chunk_document
from app.retrieval.extractors import extract_document
from app.retrieval.schemas import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    DocumentExtractionError,
    compute_document_id,
)
from app.retrieval.vector_store import AdminDocumentIngestionRepository, DocumentVectorStoreError
from app.services.llm_service import LLMService

RETRIEVAL_PIPELINE_VERSION = "7b.1"
_NORMALIZER_VERSION = 1


class IngestionConfigurationError(ValueError):
    """Raised when offline ingestion arguments or environment settings are invalid."""


class DocumentSourceChangedError(DocumentVectorStoreError):
    """Raised when on-disk source hash or rename invariants change before atomic DB commit."""


def compute_pipeline_fingerprint(settings: Settings) -> str:
    """Compute a deterministic SHA-256 fingerprint across extraction/chunking/embedding config."""
    payload = {
        "pipeline_version": RETRIEVAL_PIPELINE_VERSION,
        "normalizer_version": _NORMALIZER_VERSION,
        "chunk_size_chars": int(settings.retrieval_chunk_size_chars),
        "chunk_overlap_chars": int(settings.retrieval_chunk_overlap_chars),
        "embedding_model": settings.embedding_model,
        "embedding_dimensions": int(settings.embedding_dimensions),
        "embedding_max_input_tokens": int(settings.embedding_max_input_tokens),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class ScannedCandidate:
    document_id: str
    document_name: str
    relative_path: str
    extension: str
    entry_path: Path
    raw_bytes: bytes
    file_sha256: str
    size_bytes: int


@dataclass(slots=True)
class ScanInventory:
    root: Path
    candidates: list[ScannedCandidate] = field(default_factory=list)
    seen_relative_paths: set[str] = field(default_factory=set)
    empty_or_invalid_files: list[tuple[str, str, str]] = field(default_factory=list)
    directory_errors: int = 0
    file_read_errors: int = 0
    symlink_or_traversal_skips: int = 0
    max_files_reached: bool = False

    @property
    def inventory_complete(self) -> bool:
        """True only when every directory and non-symlink approved path was traversed cleanly."""
        return (
            self.directory_errors == 0
            and self.file_read_errors == 0
            and self.symlink_or_traversal_skips == 0
            and not self.max_files_reached
        )


OutcomeStatus = Literal[
    "ingested",
    "updated",
    "renamed",
    "skipped_unchanged",
    "rejected_empty",
    "rejected_invalid",
    "failed",
    "dry_run_would_ingest",
    "dry_run_would_rename",
    "dry_run_would_skip",
]


class DocumentIngestionOutcome(BaseModel):
    """Per-file outcome entry returned in the CLI ingestion report."""

    model_config = ConfigDict(extra="forbid")

    relative_path: str
    document_id: str | None = None
    previous_relative_path: str | None = None
    status: OutcomeStatus
    chunk_count: int = 0
    reason: str | None = None


class IngestionReport(BaseModel):
    """Structured summary produced by offline document ingestion."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool
    is_synthetic: bool
    pipeline_version: str
    pipeline_fingerprint: str
    inventory_complete: bool
    directory_errors: int = 0
    file_read_errors: int = 0
    symlink_or_traversal_skips: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    duplicate_content_groups: list[list[str]] = Field(default_factory=list)
    pruned_paths: list[str] = Field(default_factory=list)
    prune_aborted: bool = False
    prune_aborted_reason: str | None = None
    outcomes: list[DocumentIngestionOutcome] = Field(default_factory=list)


def _validate_target_file_arg(target_file: str) -> str:
    cleaned = target_file.strip().replace("\\", "/")
    if not cleaned:
        raise IngestionConfigurationError("--file must not be empty.")
    if cleaned.startswith("/") or ":" in cleaned or "\x00" in cleaned:
        raise IngestionConfigurationError("Invalid --file path: absolute paths or colons are forbidden.")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        raise IngestionConfigurationError("Invalid --file path: traversal tokens are forbidden.")
    return "/".join(parts)


def scan_repository_inventory(
    *,
    root_dir: str | Path,
    max_file_bytes: int,
    max_files: int = 500,
    target_file: str | None = None,
) -> ScanInventory:
    """Safely traverse root_dir (or single target_file) while tracking inventory completeness."""
    resolved_root = validate_docs_root_dir(root_dir)
    inventory = ScanInventory(root=resolved_root)

    if target_file is not None:
        rel_posix = _validate_target_file_arg(target_file)
        entry_path = resolved_root / rel_posix
        try:
            lstat_res = os.lstat(entry_path)
            resolved = entry_path.resolve(strict=True)
        except OSError as exc:
            raise IngestionConfigurationError(f"Target file '{rel_posix}' does not exist or cannot be accessed.") from exc
        if (
            _is_reparse_or_symlink_stat(lstat_res)
            or not _verify_parent_chain_non_symlink(entry_path, resolved_root)
            or not resolved.is_relative_to(resolved_root)
        ):
            inventory.symlink_or_traversal_skips += 1
            raise IngestionConfigurationError(f"Target file '{rel_posix}' is a symlink or outside repository root.")
        if not stat.S_ISREG(lstat_res.st_mode):
            raise IngestionConfigurationError(f"Target file '{rel_posix}' is not a regular file.")
        ext = resolved.suffix.lower()
        if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
            raise IngestionConfigurationError(f"Unsupported extension '{ext}' on '{rel_posix}'.")
        _process_scanned_file(
            inventory=inventory,
            entry_path=entry_path,
            resolved_path=resolved,
            rel_posix=resolved.relative_to(resolved_root).as_posix(),
            lstat_res=lstat_res,
            max_file_bytes=max_file_bytes,
        )
        return inventory

    pending_dirs: list[Path] = [resolved_root]
    while pending_dirs:
        current_dir = pending_dirs.pop(0)
        try:
            entries = sorted(os.scandir(current_dir), key=lambda e: e.name)
        except OSError:
            inventory.directory_errors += 1
            continue

        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_symlink():
                inventory.symlink_or_traversal_skips += 1
                continue

            entry_path = Path(entry.path)
            try:
                lstat_res = os.lstat(entry_path)
            except OSError:
                inventory.file_read_errors += 1
                continue

            if _is_reparse_or_symlink_stat(lstat_res):
                inventory.symlink_or_traversal_skips += 1
                continue

            try:
                resolved = entry_path.resolve(strict=True)
            except OSError:
                inventory.file_read_errors += 1
                continue

            if not resolved.is_relative_to(resolved_root) or (
                os.path.commonpath([str(resolved_root), str(resolved)]) != str(resolved_root)
            ):
                inventory.symlink_or_traversal_skips += 1
                continue

            if stat.S_ISDIR(lstat_res.st_mode):
                pending_dirs.append(resolved)
                continue

            if not stat.S_ISREG(lstat_res.st_mode):
                inventory.symlink_or_traversal_skips += 1
                continue

            ext = resolved.suffix.lower()
            if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
                continue

            if len(inventory.seen_relative_paths) >= max_files:
                inventory.max_files_reached = True
                break

            rel_posix = resolved.relative_to(resolved_root).as_posix()
            _process_scanned_file(
                inventory=inventory,
                entry_path=entry_path,
                resolved_path=resolved,
                rel_posix=rel_posix,
                lstat_res=lstat_res,
                max_file_bytes=max_file_bytes,
            )

        if inventory.max_files_reached:
            break

    inventory.candidates.sort(key=lambda c: c.relative_path)
    return inventory


def _process_scanned_file(
    *,
    inventory: ScanInventory,
    entry_path: Path,
    resolved_path: Path,
    rel_posix: str,
    lstat_res: os.stat_result,
    max_file_bytes: int,
) -> None:
    ext = resolved_path.suffix.lower()
    if lstat_res.st_size <= 0:
        inventory.seen_relative_paths.add(rel_posix)
        inventory.empty_or_invalid_files.append(
            (rel_posix, "rejected_empty", f"Document '{resolved_path.name}' is empty (0 bytes).")
        )
        return
    if lstat_res.st_size > max_file_bytes:
        inventory.seen_relative_paths.add(rel_posix)
        inventory.empty_or_invalid_files.append(
            (
                rel_posix,
                "rejected_invalid",
                f"Document '{resolved_path.name}' exceeds max_file_bytes={max_file_bytes}.",
            )
        )
        return

    raw_bytes = _safe_open_and_read_file(entry_path, inventory.root, max_file_bytes)
    if raw_bytes is None:
        inventory.file_read_errors += 1
        return

    inventory.seen_relative_paths.add(rel_posix)
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    inventory.candidates.append(
        ScannedCandidate(
            document_id=compute_document_id(rel_posix),
            document_name=resolved_path.name,
            relative_path=rel_posix,
            extension=ext,
            entry_path=entry_path,
            raw_bytes=raw_bytes,
            file_sha256=file_sha256,
            size_bytes=len(raw_bytes),
        )
    )


def _is_empty_extraction_reason(msg: str) -> bool:
    lowered = msg.lower()
    return any(
        needle in lowered
        for needle in (
            "empty",
            "no extractable text",
            "no usable",
            "no pages",
            "zero chunks",
        )
    )


def _find_unambiguous_renames(
    *,
    inventory: ScanInventory,
    partition_docs: list[dict[str, Any]],
    hash_to_relpaths: dict[str, list[str]],
    conflicting_doc_ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Map new_document_id -> old_db_row ONLY when content hash and orphan status are unambiguous."""
    if not inventory.inventory_complete:
        return {}

    existing_by_id = {str(d["document_id"]): d for d in partition_docs}
    missing_db_rows = [
        d
        for d in partition_docs
        if str(d["relative_path"]) not in inventory.seen_relative_paths
    ]
    if not missing_db_rows:
        return {}

    missing_by_hash: dict[str, list[dict[str, Any]]] = {}
    for row in missing_db_rows:
        missing_by_hash.setdefault(str(row["file_sha256"]), []).append(row)

    new_by_hash: dict[str, list[ScannedCandidate]] = {}
    for cand in inventory.candidates:
        if cand.document_id not in existing_by_id and cand.document_id not in conflicting_doc_ids:
            new_by_hash.setdefault(cand.file_sha256, []).append(cand)

    db_count_by_hash: dict[str, int] = {}
    for row in partition_docs:
        sha = str(row["file_sha256"])
        db_count_by_hash[sha] = db_count_by_hash.get(sha, 0) + 1

    renames: dict[str, dict[str, Any]] = {}
    for file_hash, new_cands in new_by_hash.items():
        if len(new_cands) != 1:
            continue
        if len(hash_to_relpaths.get(file_hash, [])) != 1:
            continue
        missing_matches = missing_by_hash.get(file_hash, [])
        if len(missing_matches) != 1:
            continue
        # Ensure no other active on-disk DB row in this partition shares this same hash.
        if db_count_by_hash.get(file_hash, 0) != 1:
            continue
        renames[new_cands[0].document_id] = missing_matches[0]
    return renames


async def run_document_ingestion(
    *,
    settings: Settings,
    admin_repo: AdminDocumentIngestionRepository,
    llm_service: LLMService | None,
    docs_root: str | Path | None = None,
    apply_schema: bool = False,
    readonly_role: str | None = None,
    prune: bool = False,
    target_file: str | None = None,
    is_synthetic: bool = False,
    dry_run: bool = False,
    max_files: int = 500,
) -> IngestionReport:
    """Execute the full Stage 7B-3 offline ingestion workflow and return a structured report."""
    if prune and target_file is not None:
        raise IngestionConfigurationError(
            "--prune cannot be combined with --file; full repository scan is required for pruning."
        )
    if not dry_run and llm_service is None:
        raise IngestionConfigurationError(
            "LLMService with valid Gemini configuration is required when not running in --dry-run mode."
        )

    pipeline_fp = compute_pipeline_fingerprint(settings)
    if apply_schema and not dry_run:
        admin_repo.apply_schema(readonly_role=readonly_role)
    elif not dry_run:
        admin_repo.verify_schema()

    root_to_scan = docs_root if docs_root is not None else settings.mcp_docs_root_dir
    inventory = scan_repository_inventory(
        root_dir=root_to_scan,
        max_file_bytes=settings.mcp_docs_max_file_bytes,
        max_files=max_files,
        target_file=target_file,
    )

    outcomes: list[DocumentIngestionOutcome] = [
        DocumentIngestionOutcome(
            relative_path=rel,
            document_id=compute_document_id(rel),
            status=status,  # type: ignore[arg-type]
            reason=reason,
        )
        for rel, status, reason in inventory.empty_or_invalid_files
    ]

    hash_to_relpaths: dict[str, list[str]] = {}
    for cand in inventory.candidates:
        hash_to_relpaths.setdefault(cand.file_sha256, []).append(cand.relative_path)

    duplicate_groups = [
        sorted(paths)
        for paths in hash_to_relpaths.values()
        if len(paths) > 1
    ]
    duplicate_groups.sort()

    try:
        partition_docs = admin_repo.list_documents_for_sync(is_synthetic=is_synthetic)
    except DocumentVectorStoreError:
        if not dry_run:
            raise
        partition_docs = []

    # Check every candidate's existing state (even across opposite is_synthetic partition)
    existing_states: dict[str, dict[str, Any] | None] = {}
    conflicting_doc_ids: set[str] = set()
    for cand in inventory.candidates:
        try:
            existing = admin_repo.get_document_state(document_id=cand.document_id)
        except DocumentVectorStoreError:
            if dry_run:
                existing = None
            else:
                raise
        existing_states[cand.document_id] = existing
        if existing is not None and bool(existing["is_synthetic"]) != bool(is_synthetic):
            conflicting_doc_ids.add(cand.document_id)

    rename_map = (
        _find_unambiguous_renames(
            inventory=inventory,
            partition_docs=partition_docs,
            hash_to_relpaths=hash_to_relpaths,
            conflicting_doc_ids=conflicting_doc_ids,
        )
        if target_file is None
        else {}
    )

    for cand in inventory.candidates:
        if cand.document_id in conflicting_doc_ids:
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    status="failed",
                    reason=(
                        f"Partition conflict: '{cand.relative_path}' is already indexed under "
                        f"is_synthetic={not is_synthetic}."
                    ),
                )
            )
            continue

        existing = existing_states[cand.document_id]
        rename_source = rename_map.get(cand.document_id)

        if (
            existing is not None
            and rename_source is None
            and str(existing["file_sha256"]) == cand.file_sha256
            and str(existing["pipeline_fingerprint"]) == pipeline_fp
            and str(existing["embedding_model"]) == settings.embedding_model
            and int(existing["embedding_dimensions"]) == EMBEDDING_DIMENSIONS
        ):
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    status="dry_run_would_skip" if dry_run else "skipped_unchanged",
                    chunk_count=int(existing.get("chunk_count") or 0),
                    reason="File hash and pipeline fingerprint unchanged.",
                )
            )
            continue

        try:
            extracted = extract_document(
                raw_bytes=cand.raw_bytes,
                document_name=cand.document_name,
                relative_path=cand.relative_path,
                max_file_bytes=settings.mcp_docs_max_file_bytes,
                max_pages=settings.mcp_docs_max_pages,
                is_synthetic=is_synthetic,
            )
            chunks = chunk_document(
                extracted,
                chunk_size=settings.retrieval_chunk_size_chars,
                chunk_overlap=settings.retrieval_chunk_overlap_chars,
            )
        except DocumentExtractionError as exc:
            err_status: OutcomeStatus = (
                "rejected_empty" if _is_empty_extraction_reason(str(exc)) else "rejected_invalid"
            )
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    status=err_status,
                    reason=str(exc),
                )
            )
            continue

        if not chunks:
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    status="rejected_empty",
                    reason="Document produced zero usable chunks after extraction.",
                )
            )
            continue

        if dry_run:
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    previous_relative_path=(
                        str(rename_source["relative_path"]) if rename_source else None
                    ),
                    status="dry_run_would_rename" if rename_source else "dry_run_would_ingest",
                    chunk_count=len(chunks),
                )
            )
            continue

        assert llm_service is not None
        try:
            embed_resp = await llm_service.embed_texts(
                [chunk.text for chunk in chunks],
                task_type="RETRIEVAL_DOCUMENT",
                title=cand.document_name,
            )
        except Exception as exc:  # noqa: BLE001
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    status="failed",
                    reason=f"Embedding failed prior to DB transaction: {type(exc).__name__}: {exc}",
                )
            )
            continue

        doc_record = {
            "document_id": cand.document_id,
            "document_name": cand.document_name,
            "relative_path": cand.relative_path,
            "extension": cand.extension,
            "policy_topic": extracted.policy_topic,
            "file_sha256": cand.file_sha256,
            "pipeline_fingerprint": pipeline_fp,
            "pipeline_version": RETRIEVAL_PIPELINE_VERSION,
            "chunk_size_chars": int(settings.retrieval_chunk_size_chars),
            "chunk_overlap_chars": int(settings.retrieval_chunk_overlap_chars),
            "size_bytes": cand.size_bytes,
            "page_count": extracted.page_count,
            "embedding_model": embed_resp.model,
            "embedding_dimensions": EMBEDDING_DIMENSIONS,
            "is_synthetic": bool(is_synthetic),
        }

        old_doc_id = str(rename_source["document_id"]) if rename_source else None
        old_rel_path = str(rename_source["relative_path"]) if rename_source else None

        def _revalidate_source() -> None:
            fresh_bytes = _safe_open_and_read_file(
                cand.entry_path,
                inventory.root,
                settings.mcp_docs_max_file_bytes,
            )
            if fresh_bytes is None:
                raise DocumentSourceChangedError(
                    f"Source file '{cand.relative_path}' became unreadable or invalid before DB write."
                )
            fresh_sha = hashlib.sha256(fresh_bytes).hexdigest()
            if fresh_sha != cand.file_sha256:
                raise DocumentSourceChangedError(
                    f"Source file '{cand.relative_path}' changed during embedding; aborting atomic write."
                )
            if old_rel_path is not None:
                old_candidate = inventory.root / old_rel_path
                if old_candidate.exists() or old_candidate.is_symlink():
                    raise DocumentSourceChangedError(
                        f"Previous rename path '{old_rel_path}' reappeared before atomic DB commit."
                    )

        try:
            admin_repo.replace_document_and_chunks(
                doc_record=doc_record,
                chunks=chunks,
                embeddings=embed_resp.embeddings,
                pre_lock_verifier=_revalidate_source,
                delete_previous_document_id=old_doc_id,
            )
            final_status: OutcomeStatus = (
                "renamed" if rename_source else ("updated" if existing is not None else "ingested")
            )
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    previous_relative_path=old_rel_path,
                    status=final_status,
                    chunk_count=len(chunks),
                )
            )
        except Exception as exc:  # noqa: BLE001
            outcomes.append(
                DocumentIngestionOutcome(
                    relative_path=cand.relative_path,
                    document_id=cand.document_id,
                    previous_relative_path=old_rel_path,
                    status="failed",
                    reason=str(exc),
                )
            )

    pruned_paths: list[str] = []
    prune_aborted = False
    prune_aborted_reason: str | None = None

    if prune:
        if not inventory.inventory_complete:
            prune_aborted = True
            prune_aborted_reason = (
                "Aborted --prune because repository inventory is incomplete "
                f"(directory_errors={inventory.directory_errors}, "
                f"file_read_errors={inventory.file_read_errors}, "
                f"symlink_or_traversal_skips={inventory.symlink_or_traversal_skips}, "
                f"max_files_reached={inventory.max_files_reached})."
            )
        elif dry_run:
            pruned_paths = sorted(
                str(d["relative_path"])
                for d in partition_docs
                if str(d["relative_path"]) not in inventory.seen_relative_paths
            )
        else:
            pruned_paths = admin_repo.prune_documents_by_paths(
                keep_relative_paths=sorted(inventory.seen_relative_paths),
                is_synthetic=is_synthetic,
            )

    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1

    return IngestionReport(
        dry_run=dry_run,
        is_synthetic=bool(is_synthetic),
        pipeline_version=RETRIEVAL_PIPELINE_VERSION,
        pipeline_fingerprint=pipeline_fp,
        inventory_complete=inventory.inventory_complete,
        directory_errors=inventory.directory_errors,
        file_read_errors=inventory.file_read_errors,
        symlink_or_traversal_skips=inventory.symlink_or_traversal_skips,
        counts=counts,
        duplicate_content_groups=duplicate_groups,
        pruned_paths=pruned_paths,
        prune_aborted=prune_aborted,
        prune_aborted_reason=prune_aborted_reason,
        outcomes=outcomes,
    )
