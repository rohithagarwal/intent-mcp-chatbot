"""Stage 7B-3 tests: offline ingestion CLI, fingerprinting, atomic replacement, renames, and pruning."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import EMBEDDING_DIMENSIONS, Settings
from app.llm.providers.gemini import GeminiProvider
from app.retrieval.ingestion import (
    RETRIEVAL_PIPELINE_VERSION,
    IngestionConfigurationError,
    compute_pipeline_fingerprint,
    run_document_ingestion,
)
from app.retrieval.vector_store import AdminDocumentIngestionRepository
from app.services.llm_service import LLMService
from scripts import ingest_documents
from tests.test_document_retrieval_stage7a import _build_docx_bytes, _build_pdf_bytes
from tests.test_vector_store_stage7b import (
    _ADMIN_DSN,
    _READONLY_DSN,
    _FakePgConnection,
    _compliant_state,
    _unit_vec,
)


def _make_settings(docs_root: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "gemini_api_key": "AIzaSyFakeIngestionKey1234567890",
        "mcp_docs_root_dir": str(docs_root),
        "mcp_docs_max_file_bytes": 262_144,
        "mcp_docs_max_pages": 50,
        "retrieval_chunk_size_chars": 400,
        "retrieval_chunk_overlap_chars": 60,
        "embedding_batch_size": 2,
        "llm_max_retries": 0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


class _RecordingEmbeddingClient:
    """Fake google-genai client tracking count_tokens and embed_content calls."""

    def __init__(self, *, fail_embed_on_call: int | None = None, over_limit_substring: str | None = None) -> None:
        self.count_calls: list[str] = []
        self.embed_calls: list[list[str]] = []
        self._fail_embed_on_call = fail_embed_on_call
        self._over_limit_substring = over_limit_substring
        self.aio = SimpleNamespace(models=self)

    async def count_tokens(self, *, model: str, contents: str, config: Any = None) -> Any:
        del model, config
        self.count_calls.append(contents)
        if self._over_limit_substring and self._over_limit_substring in contents:
            return SimpleNamespace(total_tokens=2001)
        return SimpleNamespace(total_tokens=64)

    async def embed_content(self, *, model: str, contents: list[str], config: Any = None) -> Any:
        del model, config
        call_idx = len(self.embed_calls) + 1
        self.embed_calls.append(list(contents))
        if self._fail_embed_on_call is not None and call_idx == self._fail_embed_on_call:
            raise RuntimeError("Simulated Gemini mid-batch failure")
        return SimpleNamespace(
            embeddings=[
                SimpleNamespace(values=_unit_vec(idx % 10, dim=EMBEDDING_DIMENSIONS))
                for idx, _ in enumerate(contents)
            ]
        )


def _make_llm(settings: Settings, fake_client: _RecordingEmbeddingClient) -> LLMService:
    return LLMService(GeminiProvider(settings, client=fake_client), settings)


def _make_admin_repo(state: dict[str, Any]) -> AdminDocumentIngestionRepository:
    return AdminDocumentIngestionRepository(
        admin_dsn=_ADMIN_DSN,
        runtime_dsn=_READONLY_DSN,
        conn_factory=lambda *a, **k: _FakePgConnection(state),
        register_vector_fn=lambda c: None,
    )


class TestIngestionIdempotencyAndMultiFormat:
    def test_ingests_all_approved_formats_and_skips_unchanged_until_pipeline_changes(
        self,
        tmp_path: Path,
    ) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "Leave_Policy.pdf").write_bytes(
            _build_pdf_bytes(["Employees receive 18 days of annual leave."], subject="leave policy")
        )
        (docs_dir / "Vendor_Guide.docx").write_bytes(
            _build_docx_bytes(headings_and_paragraphs=[("Scope", "Vendors submit annual compliance.")])
        )
        (docs_dir / "Security.md").write_text(
            "# Security\nTopic: security policy\n\n## Access\nUse read-only database roles.\n",
            encoding="utf-8",
        )
        (docs_dir / "Notes.txt").write_text("General onboarding note without topic.", encoding="utf-8")
        (docs_dir / "Rules.json").write_text(
            json.dumps({"policy_topic": "audit", "section": "Logs", "excerpt": "Keep audit logs."}),
            encoding="utf-8",
        )

        state = _compliant_state()
        repo = _make_admin_repo(state)
        settings = _make_settings(docs_dir)
        fake_client = _RecordingEmbeddingClient()
        llm = _make_llm(settings, fake_client)

        report1 = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=llm,
                is_synthetic=False,
            )
        )
        assert report1.counts["ingested"] == 5
        assert len(state["docs"]) == 5
        assert len(fake_client.embed_calls) == 5
        notes_doc = [d for d in state["docs"].values() if d["document_name"] == "Notes.txt"][0]
        assert notes_doc["policy_topic"] is None
        assert notes_doc["pipeline_version"] == RETRIEVAL_PIPELINE_VERSION
        assert notes_doc["is_synthetic"] is False

        # Re-run unchanged -> idempotent skip with 0 Gemini calls
        fake_client.count_calls.clear()
        fake_client.embed_calls.clear()
        report2 = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=llm,
                is_synthetic=False,
            )
        )
        assert report2.counts["skipped_unchanged"] == 5
        assert len(fake_client.count_calls) == 0
        assert len(fake_client.embed_calls) == 0

        # Change chunk_size -> pipeline_fingerprint changes -> triggers re-ingestion despite identical file SHA-256
        changed_settings = _make_settings(docs_dir, retrieval_chunk_size_chars=500)
        assert compute_pipeline_fingerprint(changed_settings) != compute_pipeline_fingerprint(settings)
        llm_changed = _make_llm(changed_settings, fake_client)
        report3 = asyncio.run(
            run_document_ingestion(
                settings=changed_settings,
                admin_repo=repo,
                llm_service=llm_changed,
                is_synthetic=False,
            )
        )
        assert report3.counts["updated"] == 5
        assert len(fake_client.embed_calls) == 5


class TestFailureRollbackRevalidationAndEmptyDocs:
    def test_empty_and_invalid_docs_rejected_before_db_write_preserving_existing_index(
        self,
        tmp_path: Path,
    ) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        policy = docs_dir / "Policy.md"
        policy.write_text("# Policy\n\nValid approved content line here.\n", encoding="utf-8")
        (docs_dir / "Empty.txt").write_bytes(b"")
        (docs_dir / "Blank_Scan.pdf").write_bytes(_build_pdf_bytes([""]))
        (docs_dir / "Corrupt.pdf").write_bytes(b"%PDF-1.4 truncated")

        state = _compliant_state()
        repo = _make_admin_repo(state)
        settings = _make_settings(docs_dir)
        fake_client = _RecordingEmbeddingClient()
        llm = _make_llm(settings, fake_client)

        r1 = asyncio.run(run_document_ingestion(settings=settings, admin_repo=repo, llm_service=llm))
        assert r1.counts["ingested"] == 1
        assert r1.counts["rejected_empty"] == 2
        assert r1.counts["rejected_invalid"] == 1
        assert len(state["docs"]) == 1
        orig_chunks = list(state["chunks"])

        # Now overwrite Policy.md with whitespace/empty content -> must NOT delete previously indexed data!
        policy.write_text("   \n\n  ", encoding="utf-8")
        r2 = asyncio.run(run_document_ingestion(settings=settings, admin_repo=repo, llm_service=llm))
        assert r2.counts["rejected_empty"] == 3
        assert len(state["docs"]) == 1
        assert state["chunks"] == orig_chunks

    def test_embedding_failure_source_hash_change_and_sql_rollback_preserve_prior_data(
        self,
        tmp_path: Path,
    ) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        doc_path = docs_dir / "Handbook.md"
        doc_path.write_text("## Section 1\nOriginal version one text.\n", encoding="utf-8")

        state = _compliant_state()
        repo = _make_admin_repo(state)
        settings = _make_settings(docs_dir, retrieval_chunk_size_chars=220, retrieval_chunk_overlap_chars=30)

        # Initial commit
        r1 = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=_make_llm(settings, _RecordingEmbeddingClient()),
            )
        )
        assert r1.counts["ingested"] == 1
        v1_chunks = list(state["chunks"])
        v1_sha = list(state["docs"].values())[0]["file_sha256"]

        # 1. Update with multi-chunk text where token check rejects chunk -> 0 embed calls & v1 intact
        doc_path.write_text(
            "## S1\n" + ("Part A words. " * 20) + "\n## S2\nOVER_LIMIT_TOKEN content.\n",
            encoding="utf-8",
        )
        fail_token_client = _RecordingEmbeddingClient(over_limit_substring="OVER_LIMIT_TOKEN")
        r2 = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=_make_llm(settings, fail_token_client),
            )
        )
        assert r2.counts["failed"] == 1
        assert len(fail_token_client.embed_calls) == 0
        assert list(state["docs"].values())[0]["file_sha256"] == v1_sha
        assert state["chunks"] == v1_chunks

        # 2. Source hash changes on disk between initial read and transactional revalidation
        doc_path.write_text("## S1\nVersion two content before race.\n", encoding="utf-8")

        class _MutatingDuringEmbedClient(_RecordingEmbeddingClient):
            async def embed_content(self, *, model: str, contents: list[str], config: Any = None) -> Any:
                doc_path.write_text("## S1\nConcurrent disk modification!\n", encoding="utf-8")
                return await super().embed_content(model=model, contents=contents, config=config)

        r3 = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=_make_llm(settings, _MutatingDuringEmbedClient()),
            )
        )
        assert r3.counts["failed"] == 1
        assert "changed during embedding" in (r3.outcomes[0].reason or "")
        assert list(state["docs"].values())[0]["file_sha256"] == v1_sha
        assert state["chunks"] == v1_chunks

        # 3. SQL failure during chunk INSERT triggers full rollback preserving v1
        state["fail_on_sql_substring"] = "INSERT INTO DOCUMENT_CHUNKS"
        r4 = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=_make_llm(settings, _RecordingEmbeddingClient()),
            )
        )
        state.pop("fail_on_sql_substring")
        assert r4.counts["failed"] == 1
        assert list(state["docs"].values())[0]["file_sha256"] == v1_sha
        assert state["chunks"] == v1_chunks


class TestRenamesDuplicatesIncompleteInventoryAndPartitionPruning:
    def test_unambiguous_rename_reconciles_atomically_and_ambiguous_duplicates_do_not_delete(
        self,
        tmp_path: Path,
    ) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        old_file = docs_dir / "Old_Policy.md"
        old_content = "## Rules\nStandard retention period is ninety days.\n"
        old_file.write_text(old_content, encoding="utf-8")

        state = _compliant_state()
        repo = _make_admin_repo(state)
        settings = _make_settings(docs_dir)
        llm = _make_llm(settings, _RecordingEmbeddingClient())

        asyncio.run(run_document_ingestion(settings=settings, admin_repo=repo, llm_service=llm))
        assert len(state["docs"]) == 1
        old_doc_id = list(state["docs"].keys())[0]

        # Rename file cleanly on disk (Old_Policy.md -> archive/Renamed_Policy.md)
        old_file.unlink()
        new_dir = docs_dir / "archive"
        new_dir.mkdir()
        new_file = new_dir / "Renamed_Policy.md"
        new_file.write_text(old_content, encoding="utf-8")

        rename_rep = asyncio.run(
            run_document_ingestion(settings=settings, admin_repo=repo, llm_service=llm)
        )
        assert rename_rep.counts["renamed"] == 1
        assert rename_rep.outcomes[0].previous_relative_path == "Old_Policy.md"
        assert old_doc_id not in state["docs"]
        assert len(state["docs"]) == 1
        assert list(state["docs"].values())[0]["relative_path"] == "archive/Renamed_Policy.md"

        # Now create an ambiguous duplicate copy alongside another move -> must flag duplicate & skip rename!
        dup_copy = docs_dir / "Copy_One.md"
        dup_copy.write_text(old_content, encoding="utf-8")
        dup_copy_2 = docs_dir / "Copy_Two.md"
        dup_copy_2.write_text(old_content, encoding="utf-8")
        new_file.unlink()

        dup_rep = asyncio.run(
            run_document_ingestion(settings=settings, admin_repo=repo, llm_service=llm)
        )
        assert dup_rep.counts.get("renamed", 0) == 0
        assert len(dup_rep.duplicate_content_groups) == 1
        assert dup_rep.duplicate_content_groups[0] == ["Copy_One.md", "Copy_Two.md"]
        # Old path remains present without --prune because duplicate match was ambiguous
        assert any(d["relative_path"] == "archive/Renamed_Policy.md" for d in state["docs"].values())

    def test_incomplete_inventory_aborts_prune_for_symlink_traversal_and_unreadable_entries(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        kept_file = docs_dir / "Keep.md"
        kept_file.write_text("## Keep\nKept content text.\n", encoding="utf-8")
        deleted_file = docs_dir / "To_Prune.md"
        deleted_file.write_text("## Prune\nTemporary file to prune later.\n", encoding="utf-8")

        state = _compliant_state()
        repo = _make_admin_repo(state)
        settings = _make_settings(docs_dir)
        llm = _make_llm(settings, _RecordingEmbeddingClient())

        asyncio.run(run_document_ingestion(settings=settings, admin_repo=repo, llm_service=llm))
        assert len(state["docs"]) == 2
        deleted_file.unlink()

        # Simulate a skipped symlink entry alongside Keep.md -> inventory_complete MUST be False and abort --prune!
        outside = tmp_path / "outside.md"
        outside.write_text("## Outside\nNever follow symlinks.\n", encoding="utf-8")

        class _SymEntry:
            def __init__(self, name: str, path: Path, *, symlink: bool) -> None:
                self.name = name
                self.path = str(path)
                self._symlink = symlink

            def is_symlink(self) -> bool:
                return self._symlink

        real_scandir = os.scandir

        def _fake_scandir(path: Any) -> Any:
            if Path(path) == docs_dir:
                return iter(
                    [
                        _SymEntry("Keep.md", kept_file, symlink=False),
                        _SymEntry("symlink_alias.md", outside, symlink=True),
                    ]
                )
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", _fake_scandir)
        sym_rep = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=llm,
                prune=True,
            )
        )
        monkeypatch.undo()
        assert sym_rep.inventory_complete is False
        assert sym_rep.symlink_or_traversal_skips == 1
        assert sym_rep.prune_aborted is True
        assert sym_rep.pruned_paths == []
        assert len(state["docs"]) == 2  # Missing To_Prune.md NOT deleted due to incomplete scan

        # Clean complete scan with --prune deletes only missing To_Prune.md
        clean_rep = asyncio.run(
            run_document_ingestion(
                settings=settings,
                admin_repo=repo,
                llm_service=llm,
                prune=True,
            )
        )
        assert clean_rep.inventory_complete is True
        assert clean_rep.prune_aborted is False
        assert clean_rep.pruned_paths == ["To_Prune.md"]
        assert len(state["docs"]) == 1

    def test_synthetic_vs_real_partition_isolation_on_prune_and_conflicts(
        self,
        tmp_path: Path,
    ) -> None:
        real_dir = tmp_path / "real_docs"
        synth_dir = tmp_path / "synth_docs"
        real_dir.mkdir()
        synth_dir.mkdir()

        real_a = real_dir / "Real_A.md"
        real_a.write_text("## Real A\nReal production policy A.\n", encoding="utf-8")
        synth_b = synth_dir / "Synth_B.md"
        synth_b.write_text("## Synth B\nSynthetic demo policy B.\n", encoding="utf-8")

        state = _compliant_state()
        repo = _make_admin_repo(state)

        # Ingest real_a (is_synthetic=False) and synth_b (is_synthetic=True)
        real_settings = _make_settings(real_dir)
        synth_settings = _make_settings(synth_dir)
        asyncio.run(
            run_document_ingestion(
                settings=real_settings,
                admin_repo=repo,
                llm_service=_make_llm(real_settings, _RecordingEmbeddingClient()),
                is_synthetic=False,
            )
        )
        asyncio.run(
            run_document_ingestion(
                settings=synth_settings,
                admin_repo=repo,
                llm_service=_make_llm(synth_settings, _RecordingEmbeddingClient()),
                is_synthetic=True,
            )
        )
        assert len(state["docs"]) == 2

        # Delete real_a on disk and prune under is_synthetic=False -> synth_b must survive!
        real_a.unlink()
        prune_real_rep = asyncio.run(
            run_document_ingestion(
                settings=real_settings,
                admin_repo=repo,
                llm_service=_make_llm(real_settings, _RecordingEmbeddingClient()),
                is_synthetic=False,
                prune=True,
            )
        )
        assert prune_real_rep.pruned_paths == ["Real_A.md"]
        assert len(state["docs"]) == 1
        assert list(state["docs"].values())[0]["relative_path"] == "Synth_B.md"
        assert list(state["docs"].values())[0]["is_synthetic"] is True

        # Re-add real doc, remove synth_b, and prune under is_synthetic=True -> real doc must survive!
        real_c = real_dir / "Real_C.md"
        real_c.write_text("## Real C\nReal production policy C.\n", encoding="utf-8")
        asyncio.run(
            run_document_ingestion(
                settings=real_settings,
                admin_repo=repo,
                llm_service=_make_llm(real_settings, _RecordingEmbeddingClient()),
                is_synthetic=False,
            )
        )
        synth_b.unlink()
        prune_synth_rep = asyncio.run(
            run_document_ingestion(
                settings=synth_settings,
                admin_repo=repo,
                llm_service=_make_llm(synth_settings, _RecordingEmbeddingClient()),
                is_synthetic=True,
                prune=True,
            )
        )
        assert prune_synth_rep.pruned_paths == ["Synth_B.md"]
        assert len(state["docs"]) == 1
        assert list(state["docs"].values())[0]["relative_path"] == "Real_C.md"
        assert list(state["docs"].values())[0]["is_synthetic"] is False

        # Partition conflict check: trying to ingest Real_C.md into synthetic partition fails safely
        dup_in_synth = synth_dir / "Real_C.md"
        dup_in_synth.write_text("## Real C\nOverwrite attempt.\n", encoding="utf-8")
        conflict_rep = asyncio.run(
            run_document_ingestion(
                settings=synth_settings,
                admin_repo=repo,
                llm_service=_make_llm(synth_settings, _RecordingEmbeddingClient()),
                is_synthetic=True,
            )
        )
        assert conflict_rep.counts["failed"] == 1
        assert "Partition conflict" in (conflict_rep.outcomes[0].reason or "")
        assert list(state["docs"].values())[0]["is_synthetic"] is False


class TestDryRunAndCLISafety:
    def test_dry_run_and_cli_entry_validations(self, tmp_path: Path) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "Guide.md").write_text("## Guide\nDry run check text.\n", encoding="utf-8")

        state = _compliant_state()
        repo = _make_admin_repo(state)
        settings = _make_settings(docs_dir)
        fake_client = _RecordingEmbeddingClient()
        llm = _make_llm(settings, fake_client)

        exit_code, report = asyncio.run(
            ingest_documents.run_cli_async(
                ["--docs-root", str(docs_dir), "--dry-run", "--real"],
                settings=settings,
                llm_service=llm,
                admin_repo=repo,
            )
        )
        assert exit_code == 0
        assert report is not None
        assert report.dry_run is True
        assert report.counts["dry_run_would_ingest"] == 1
        assert len(fake_client.count_calls) == 0
        assert len(fake_client.embed_calls) == 0
        assert len(state["docs"]) == 0

        # Reject --prune combined with --file
        with pytest.raises(IngestionConfigurationError, match="--prune cannot be combined with --file"):
            asyncio.run(
                ingest_documents.run_cli_async(
                    ["--docs-root", str(docs_dir), "--prune", "--file", "Guide.md"],
                    settings=settings,
                    llm_service=llm,
                    admin_repo=repo,
                )
            )
