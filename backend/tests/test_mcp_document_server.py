from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.mcp import (
    MCPClientManager,
    MCPServerConfig,
    MCPToolNotAllowedError,
    build_default_mcp_allowlist,
)
from app.mcp.servers.document_server import (
    DocumentRepositoryExecutor,
    _safe_open_and_read_file,
    validate_docs_root_dir,
)
from app.skills.schemas import DocumentExcerptRecord, ExecutionContext

_BACKEND_DIR = Path(__file__).resolve().parent.parent


class TestDocumentSandboxSecurity:
    def test_rejects_missing_file_or_symlink_root_dir(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            validate_docs_root_dir("")

        with pytest.raises(ValueError, match="does not exist"):
            validate_docs_root_dir(tmp_path / "missing")

        regular_file = tmp_path / "file.txt"
        regular_file.write_text("hello", encoding="utf-8")
        with pytest.raises(ValueError, match="directory"):
            validate_docs_root_dir(regular_file)

    def test_blocks_path_traversal_unapproved_extensions_hidden_and_oversized_files(
        self,
        tmp_path: Path,
    ) -> None:
        repo = tmp_path / "docs"
        repo.mkdir()
        (repo / "Policy_One.md").write_text(
            "# Policy One\nTopic: leave policy\n\n## Section 1.0 - Leave\nEmployees receive 18 days annual leave.\n",
            encoding="utf-8",
        )
        (repo / "Policy_Two.json").write_text(
            json.dumps(
                {
                    "policy_topic": "security policy",
                    "section": "Section 3.1 - Access",
                    "excerpt": "Use least-privilege read-only credentials for MCP integrations.",
                }
            ),
            encoding="utf-8",
        )
        # Disallowed extensions & hidden files must never be exposed
        (repo / ".env").write_text("SECRET_KEY=do_not_read", encoding="utf-8")
        (repo / "manual.pdf").write_bytes(b"%PDF-1.4 fake binary content leave policy")
        (repo / "handbook.docx").write_bytes(b"PK fake docx content leave policy")
        # Oversized file must be excluded
        (repo / "huge_notes.txt").write_text("leave " * 1000, encoding="utf-8")

        executor = DocumentRepositoryExecutor(root_dir=repo, max_file_bytes=1500, max_excerpts=10)
        listed = executor.list_documents()
        names = {item["document_name"] for item in listed["documents"]}
        assert names == {"Policy_One.md", "Policy_Two.json"}

        # Path traversal & NUL-byte inputs rejected
        for bad_name in ("../../.env", "..\\secret.txt", "/etc/passwd", "C:\\Windows\\win.ini", "doc\x00.md"):
            with pytest.raises(ValueError, match="Invalid 'document_name'|invalid control characters"):
                executor.search_documents(document_name=bad_name)

        # Search finds approved markdown & json only
        leave_hits = executor.search_documents(policy_topic="leave policy")
        assert len(leave_hits["excerpts"]) == 1
        record = DocumentExcerptRecord.model_validate(leave_hits["excerpts"][0])
        assert record.document_name == "Policy_One.md"
        assert record.section == "Section 1.0 - Leave"

        sec_hits = executor.search_documents(search_query="least-privilege credentials")
        assert len(sec_hits["excerpts"]) == 1
        assert sec_hits["excerpts"][0]["document_name"] == "Policy_Two.json"

    def test_blocks_symlink_root_and_symlink_or_resolved_escapes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_secret = outside_dir / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_OUTSIDE_CONTENT leave policy", encoding="utf-8")

        repo = tmp_path / "docs"
        repo.mkdir()
        safe_file = repo / "safe.txt"
        safe_file.write_text("Safe internal guideline on leave policy.", encoding="utf-8")

        # Root directory symlink rejected
        original_is_symlink = Path.is_symlink
        monkeypatch.setattr(
            Path,
            "is_symlink",
            lambda self: True if self == repo else original_is_symlink(self),
        )
        with pytest.raises(ValueError, match="symbolic link"):
            validate_docs_root_dir(repo)
        monkeypatch.undo()

        # Simulate symlink file and out-of-root entry returned by os.scandir
        class _FakeEntry:
            def __init__(self, name: str, path: Path, *, symlink: bool = False, is_file_val: bool = True) -> None:
                self.name = name
                self.path = str(path)
                self._symlink = symlink
                self._is_file = is_file_val

            def is_symlink(self) -> bool:
                return self._symlink

            def is_dir(self, follow_symlinks: bool = False) -> bool:
                del follow_symlinks
                return not self._is_file

            def is_file(self, follow_symlinks: bool = False) -> bool:
                del follow_symlinks
                return self._is_file

        fake_entries = [
            _FakeEntry("safe.txt", safe_file, symlink=False, is_file_val=True),
            _FakeEntry("symlink_escape.txt", outside_secret, symlink=True, is_file_val=True),
            _FakeEntry("outside_resolved.txt", outside_secret, symlink=False, is_file_val=True),
        ]
        monkeypatch.setattr(os, "scandir", lambda _path: iter(fake_entries))

        executor = DocumentRepositoryExecutor(root_dir=repo)
        listed = executor.list_documents()
        assert [d["document_name"] for d in listed["documents"]] == ["safe.txt"]

        hits = executor.search_documents(search_query="TOP_SECRET_OUTSIDE_CONTENT")
        assert hits["excerpts"] == []

    def test_toctou_race_detection_rejects_swapped_inode_symlink_or_eloop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        outside_secret = tmp_path / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_SWAPPED_CONTENT", encoding="utf-8")

        repo = tmp_path / "docs"
        repo.mkdir()
        target_file = repo / "policy.md"
        target_file.write_text("Original safe policy content.", encoding="utf-8")

        # 1. Simulate race swap between lstat_before and os.open() -> fstat(fd) detects st_ino mismatch
        real_open = os.open
        real_close = os.close
        opened_fds: list[int] = []
        closed_fds: list[int] = []

        def _swap_target_on_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if Path(path) == target_file:
                fd = real_open(outside_secret, flags, *args, **kwargs)
                opened_fds.append(fd)
                return fd
            return real_open(path, flags, *args, **kwargs)

        def _track_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        monkeypatch.setattr(os, "open", _swap_target_on_open)
        monkeypatch.setattr(os, "close", _track_close)
        assert _safe_open_and_read_file(target_file, repo, 4096) is None
        assert opened_fds and opened_fds[0] in closed_fds
        monkeypatch.undo()

        # Verify repository scan excludes file when race swap occurs
        monkeypatch.setattr(os, "open", _swap_target_on_open)
        executor = DocumentRepositoryExecutor(root_dir=repo)
        assert executor.list_documents()["documents"] == []
        assert executor.search_documents(search_query="TOP_SECRET_SWAPPED_CONTENT")["excerpts"] == []
        monkeypatch.undo()

        # 2. Simulate post-open lstat detecting symlink replacement (S_ISLNK flipped after open)
        real_lstat = os.lstat
        lstat_calls = {"count": 0}

        def _symlink_after_open(path: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_lstat(path, *args, **kwargs)
            if Path(path) == target_file:
                lstat_calls["count"] += 1
                if lstat_calls["count"] >= 2:
                    vals = list(st)
                    vals[stat.ST_MODE] = stat.S_IFLNK | 0o777
                    return os.stat_result(vals)
            return st

        monkeypatch.setattr(os, "lstat", _symlink_after_open)
        assert _safe_open_and_read_file(target_file, repo, 4096) is None
        monkeypatch.undo()

        # 3. Simulate kernel O_NOFOLLOW ELOOP failure on symlink replacement
        def _raise_eloop(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if Path(path) == target_file:
                raise OSError(errno.ELOOP, "Too many levels of symbolic links")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _raise_eloop)
        assert _safe_open_and_read_file(target_file, repo, 4096) is None

    def test_safe_open_and_read_file_closes_fd_on_all_early_returns_and_read_errors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = tmp_path / "docs"
        repo.mkdir()
        target_file = repo / "sample.md"
        target_file.write_text("# Policy\nApproved text.\n", encoding="utf-8")

        real_open = os.open
        real_close = os.close
        real_fstat = os.fstat
        real_lstat = os.lstat
        real_fdopen = os.fdopen

        def _track_descriptors() -> tuple[list[int], list[int]]:
            opened: list[int] = []
            closed: list[int] = []

            def _tracked_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
                fd = real_open(path, flags, *args, **kwargs)
                if Path(path) == target_file:
                    opened.append(fd)
                return fd

            def _tracked_close(fd: int) -> None:
                if fd in opened:
                    closed.append(fd)
                real_close(fd)

            def _tracked_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
                stream = real_fdopen(fd, *args, **kwargs)
                if fd not in opened:
                    return stream

                class _TrackedStream:
                    def __enter__(self) -> Any:
                        stream.__enter__()
                        return self

                    def __exit__(self, *exc_info: Any) -> Any:
                        try:
                            return stream.__exit__(*exc_info)
                        finally:
                            closed.append(fd)

                    def read(self, *r_args: Any, **r_kwargs: Any) -> bytes:
                        return stream.read(*r_args, **r_kwargs)

                return _TrackedStream()

            monkeypatch.setattr(os, "open", _tracked_open)
            monkeypatch.setattr(os, "close", _tracked_close)
            monkeypatch.setattr(os, "fdopen", _tracked_fdopen)
            return opened, closed

        # Case 1: fd_stat reports non-regular file (FIFO)
        opened, closed = _track_descriptors()
        monkeypatch.setattr(
            os,
            "fstat",
            lambda fd: os.stat_result(
                [
                    stat.S_IFIFO | 0o600 if i == stat.ST_MODE else v
                    for i, v in enumerate(real_fstat(fd))
                ]
            ),
        )
        assert _safe_open_and_read_file(target_file, repo, 4096) is None
        assert len(opened) == 1 and closed == opened
        monkeypatch.undo()

        # Case 2: fd_stat reports oversized file (> max_file_bytes)
        opened, closed = _track_descriptors()
        monkeypatch.setattr(
            os,
            "fstat",
            lambda fd: os.stat_result(
                [
                    999_999 if i == stat.ST_SIZE else v
                    for i, v in enumerate(real_fstat(fd))
                ]
            ),
        )
        assert _safe_open_and_read_file(target_file, repo, 4096) is None
        assert len(opened) == 1 and closed == opened
        monkeypatch.undo()

        # Case 3: post-open lstat detects inode swap
        opened, closed = _track_descriptors()
        lstat_hits = {"n": 0}

        def _swapped_lstat_after(path: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_lstat(path, *args, **kwargs)
            if Path(path) == target_file:
                lstat_hits["n"] += 1
                if lstat_hits["n"] >= 2:
                    vals = list(st)
                    vals[stat.ST_INO] = int(vals[stat.ST_INO]) + 999
                    return os.stat_result(vals)
            return st

        monkeypatch.setattr(os, "lstat", _swapped_lstat_after)
        assert _safe_open_and_read_file(target_file, repo, 4096) is None
        assert len(opened) == 1 and closed == opened
        monkeypatch.undo()

        # Case 4: stream.read() raises OSError inside os.fdopen context
        opened, closed = _track_descriptors()

        class _FailingStream:
            def __init__(self, wrapped: Any, fd_val: int) -> None:
                self._wrapped = wrapped
                self._fd_val = fd_val

            def __enter__(self) -> _FailingStream:
                return self

            def __exit__(self, *exc_info: Any) -> bool:
                try:
                    self._wrapped.close()
                finally:
                    closed.append(self._fd_val)
                return False

            def read(self, *_args: Any, **_kwargs: Any) -> bytes:
                raise OSError("Simulated disk read error")

        monkeypatch.setattr(
            os,
            "fdopen",
            lambda fd, mode="rb": _FailingStream(real_fdopen(fd, mode), fd),
        )
        assert _safe_open_and_read_file(target_file, repo, 4096) is None
        assert len(opened) == 1 and closed == opened
        monkeypatch.undo()

        # Case 5: Normal read path closes descriptor cleanly
        opened, closed = _track_descriptors()
        data = _safe_open_and_read_file(target_file, repo, 4096)
        assert data is not None and b"Approved text" in data
        assert len(opened) == 1 and closed == opened


class TestDocumentMCPServerStdioE2E:
    def test_document_server_real_stdio_roundtrip_and_permission_enforcement(self) -> None:
        docs_root = _BACKEND_DIR / "data" / "documents"

        async def _run() -> None:
            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="document_server",
                        command=sys.executable,
                        args=("-m", "app.mcp.servers.document_server"),
                        cwd=str(_BACKEND_DIR),
                        env={"MCP_DOCS_ROOT_DIR": str(docs_root)},
                    )
                ],
                allowlist=build_default_mcp_allowlist(),
            )
            await manager.startup()
            try:
                discovered = {d.name for d in manager.list_discovered_tools()["document_server"]}
                assert discovered == {"doc_list_documents", "doc_search_documents"}

                # Deny-by-default blocks caller without documents:read
                with pytest.raises(MCPToolNotAllowedError):
                    await manager.call_tool(
                        "document_server",
                        "doc_list_documents",
                        {},
                        ExecutionContext(request_id="no-doc-perm", granted_permissions=frozenset(["db:read"])),
                    )

                ctx = ExecutionContext(
                    request_id="doc-e2e",
                    granted_permissions=frozenset(["documents:read"]),
                )

                listed = await manager.call_tool("document_server", "doc_list_documents", {}, ctx)
                assert listed.data["count"] == 2
                assert {d["document_name"] for d in listed.data["documents"]} == {
                    "Synthetic_Project_Allocation_Policy.md",
                    "Synthetic_Company_Leave_Policy.md",
                }

                searched = await manager.call_tool(
                    "document_server",
                    "doc_search_documents",
                    {"policy_topic": "project allocation policy"},
                    ctx,
                )
                assert searched.data["count"] >= 1
                validated = [DocumentExcerptRecord.model_validate(e) for e in searched.data["excerpts"]]
                assert validated[0].document_name == "Synthetic_Project_Allocation_Policy.md"
                assert "2 concurrent" in validated[0].excerpt
            finally:
                await manager.shutdown()

        asyncio.run(_run())

    def test_entrypoint_rejects_missing_docs_root_dir(self, tmp_path: Path) -> None:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "MCP_DOCS_ROOT_DIR": str(tmp_path / "nonexistent_dir"),
        }
        proc = subprocess.run(
            [sys.executable, "-m", "app.mcp.servers.document_server"],
            cwd=str(_BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode != 0
        assert "does not exist" in proc.stderr
