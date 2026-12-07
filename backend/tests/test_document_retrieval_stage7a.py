"""Stage 7A tests: PDF/DOCX/text/JSON extraction, normalization, chunking, security limits, and MCP server integration."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from docx import Document as DocxDocument
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
)

from app.config import Settings
from app.mcp import (
    MCPClientManager,
    MCPServerConfig,
    build_default_mcp_allowlist,
)
from app.mcp.runtime import build_mcp_server_configs
from app.mcp.servers.document_server import DocumentRepositoryExecutor
from app.retrieval.chunker import chunk_document
from app.retrieval.extractors import extract_document
from app.retrieval.normalizer import (
    normalize_extracted_text,
    normalize_optional_topic,
    normalize_section_title,
)
from app.retrieval.schemas import (
    CHUNK_ID_RE,
    DEFAULT_SECTION_NAME,
    DocumentExtractionError,
    compute_chunk_id,
    compute_document_id,
    format_source_citation,
)
from app.skills.document_skill import DocumentSkill
from app.skills.schemas import (
    DocumentExcerptRecord,
    DocumentSkillInput,
    DocumentSkillOutput,
    ExecutionContext,
)

_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_pdf_bytes(
    pages_text: list[str],
    *,
    subject: str | None = None,
    password: str | None = None,
) -> bytes:
    """Create a valid PDF in memory with optional text streams, /Subject, or encryption."""
    writer = PdfWriter()
    if subject is not None:
        writer.add_metadata({"/Subject": subject})

    for page_text in pages_text:
        page = writer.add_blank_page(width=612, height=792)
        if page_text:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            font_ref = writer._add_object(font)
            resources = DictionaryObject(
                {
                    NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
                }
            )
            page[NameObject("/Resources")] = resources

            stream = DecodedStreamObject()
            commands = ["BT", "/F1 12 Tf", "72 720 Td"]
            for idx, line in enumerate(page_text.splitlines()):
                if idx > 0:
                    commands.append("0 -18 Td")
                commands.append(f"({_escape_pdf_text(line)}) Tj")
            commands.append("ET")
            stream.set_data("\n".join(commands).encode("latin-1"))
            stream_ref = writer._add_object(stream)
            page[NameObject("/Contents")] = stream_ref

    if password is not None:
        writer.encrypt(password)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_docx_bytes(
    *,
    headings_and_paragraphs: list[tuple[str | None, str]],
    table_rows: list[list[str]] | None = None,
    subject: str | None = None,
) -> bytes:
    """Create a valid DOCX document in memory using python-docx."""
    doc = DocxDocument()
    if subject is not None:
        doc.core_properties.subject = subject

    for heading, body in headings_and_paragraphs:
        if heading:
            doc.add_heading(heading, level=1)
        if body:
            doc.add_paragraph(body)

    if table_rows:
        table = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, cell_val in enumerate(row):
                table.cell(r_idx, c_idx).text = cell_val

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _repack_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class TestSchemasAndNormalizer:
    def test_deterministic_ids_and_128bit_chunk_id_format(self) -> None:
        doc_id_1 = compute_document_id("guides/Handbook.pdf")
        doc_id_2 = compute_document_id("/guides/Handbook.pdf")
        assert doc_id_1 == doc_id_2
        assert doc_id_1 != compute_document_id("other/Handbook.pdf")

        sha = "a" * 64
        cid_0 = compute_chunk_id(document_id=doc_id_1, file_sha256=sha, chunk_index=0)
        cid_1 = compute_chunk_id(document_id=doc_id_1, file_sha256=sha, chunk_index=1)
        assert CHUNK_ID_RE.match(cid_0)
        assert CHUNK_ID_RE.match(cid_1)
        assert len(cid_0) == 4 + 32  # "CHK-" + 128-bit uppercase hex
        assert cid_0 == compute_chunk_id(document_id=doc_id_1, file_sha256=sha, chunk_index=0)
        assert cid_0 != cid_1

        with pytest.raises(ValueError):
            compute_document_id("   ")

    def test_citation_formatting_and_nullable_policy_topic_contract(self) -> None:
        doc_id = compute_document_id("Handbook.pdf")
        cid = compute_chunk_id(document_id=doc_id, file_sha256="b" * 64, chunk_index=0)
        citation = format_source_citation(
            document_name="Handbook.pdf",
            section="Page 2",
            chunk_id=cid,
            page_number=2,
            is_synthetic=False,
        )
        assert citation == f"docs:Handbook.pdf#p2 (Page 2) [{cid}]"

        record = DocumentExcerptRecord(
            document_name="Handbook.pdf",
            section=DEFAULT_SECTION_NAME,
            policy_topic=None,
            excerpt="General onboarding instructions.",
            relevance_score=0.9,
            is_synthetic=False,
            document_id=doc_id,
            chunk_id=cid,
            chunk_index=0,
            page_number=2,
            char_start=0,
            char_end=32,
            source_citation=citation,
            content_sha256="c" * 64,
        )
        assert record.policy_topic is None
        output = DocumentSkillOutput(
            operation="search_documents",
            excerpt_count=1,
            excerpts=[record],
            sources=[citation],
            is_synthetic=False,
        )
        assert output.is_synthetic is False

    def test_normalizer_defaults_and_control_char_cleanup(self) -> None:
        raw = "\ufeff\uff26\uff55\uff4c\uff4c\x00\x07\xa0text\r\nline\t\tthree\n\n\n\nfour"
        cleaned = normalize_extracted_text(raw)
        assert "\x00" not in cleaned
        assert "\x07" not in cleaned
        assert "\ufeff" not in cleaned
        assert "Full text\nline three\n\nfour" == cleaned

        assert normalize_section_title(None) == DEFAULT_SECTION_NAME == "Document"
        assert normalize_section_title("   ") == "Document"
        assert normalize_optional_topic(None) is None
        assert normalize_optional_topic("   ") is None
        assert normalize_optional_topic("  Leave Policy  ") == "Leave Policy"


class TestExtractorsAndChunker:
    def test_pdf_extraction_multipage_and_chunking_provenance(self) -> None:
        pdf_bytes = _build_pdf_bytes(
            [
                "Page one covers remote work core hours from 10 AM to 4 PM.",
                "Page two covers parental leave and annual carryover rules.",
            ],
            subject="workplace guidelines",
        )
        extracted = extract_document(
            raw_bytes=pdf_bytes,
            document_name="Workplace.pdf",
            relative_path="policies/Workplace.pdf",
            is_synthetic=False,
        )
        assert extracted.extension == ".pdf"
        assert extracted.page_count == 2
        assert extracted.policy_topic == "workplace guidelines"
        assert len(extracted.segments) == 2
        assert extracted.segments[0].page_number == 1
        assert extracted.segments[1].page_number == 2

        chunks = chunk_document(extracted, chunk_size=300, chunk_overlap=50)
        assert len(chunks) == 2
        assert chunks[0].page_number == 1
        assert chunks[1].page_number == 2
        assert CHUNK_ID_RE.match(chunks[0].chunk_id)
        assert "#p1" in chunks[0].source_citation
        assert "#p2" in chunks[1].source_citation
        assert chunks[0].char_end > chunks[0].char_start >= 0

    def test_general_pdf_and_markdown_without_topic_keep_nullable_topic_and_default_section(
        self,
    ) -> None:
        pdf_bytes = _build_pdf_bytes(["General architecture overview without explicit topic."])
        pdf_doc = extract_document(
            raw_bytes=pdf_bytes,
            document_name="Architecture_Notes.pdf",
            relative_path="Architecture_Notes.pdf",
        )
        assert pdf_doc.policy_topic is None
        assert pdf_doc.segments[0].section == DEFAULT_SECTION_NAME == "Document"
        assert pdf_doc.segments[0].page_number == 1

        md_doc = extract_document(
            raw_bytes=b"Just a general note with no topic header and no subheadings.",
            document_name="General_Note.md",
            relative_path="General_Note.md",
        )
        assert md_doc.policy_topic is None
        assert md_doc.segments[0].section == DEFAULT_SECTION_NAME == "Document"

    def test_docx_extraction_headings_tables_and_optional_subject(self) -> None:
        docx_bytes = _build_docx_bytes(
            headings_and_paragraphs=[
                ("Access Control", "All admin actions require multi-factor authentication."),
                ("Retention", "Audit logs are retained for 365 days."),
            ],
            table_rows=[["Tier", "SLA"], ["Critical", "15 minutes"]],
            subject="security handbook",
        )
        doc = extract_document(
            raw_bytes=docx_bytes,
            document_name="Security_Handbook.docx",
            relative_path="Security_Handbook.docx",
        )
        assert doc.policy_topic == "security handbook"
        assert [seg.section for seg in doc.segments] == ["Access Control", "Retention"]
        assert "Tier | SLA" in doc.segments[-1].text
        assert "Critical | 15 minutes" in doc.segments[-1].text

        plain_docx = _build_docx_bytes(
            headings_and_paragraphs=[(None, "General onboarding checklist without subject or heading.")],
        )
        plain_extracted = extract_document(
            raw_bytes=plain_docx,
            document_name="Onboarding.docx",
            relative_path="Onboarding.docx",
        )
        assert plain_extracted.policy_topic is None
        assert plain_extracted.segments[0].section == DEFAULT_SECTION_NAME

    def test_long_text_chunking_preserves_overlap_and_monotonic_offsets(self) -> None:
        long_para = " ".join(f"Sentence{i} states approved policy criteria clearly." for i in range(45))
        doc = extract_document(
            raw_bytes=f"# Long Policy\n\n## Section A\n{long_para}\n".encode("utf-8"),
            document_name="Long.md",
            relative_path="Long.md",
        )
        chunks = chunk_document(doc, chunk_size=300, chunk_overlap=60)
        assert len(chunks) >= 4
        assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
        assert len({c.chunk_id for c in chunks}) == len(chunks)
        for idx, ch in enumerate(chunks):
            assert ch.section == "Section A"
            assert ch.page_number is None
            assert ch.char_end > ch.char_start >= 0
            assert CHUNK_ID_RE.match(ch.chunk_id)
            assert ch.chunk_id in ch.source_citation
            if idx > 0:
                assert ch.char_start < chunks[idx - 1].char_end

    def test_rejects_pdf_security_and_malformed_edge_cases(self) -> None:
        # Empty / wrong magic / disallowed extension / oversized
        with pytest.raises(DocumentExtractionError, match="empty"):
            extract_document(raw_bytes=b"", document_name="empty.pdf", relative_path="empty.pdf")
        with pytest.raises(DocumentExtractionError, match="header"):
            extract_document(
                raw_bytes=b"Not a real PDF header",
                document_name="fake.pdf",
                relative_path="fake.pdf",
            )
        with pytest.raises(DocumentExtractionError, match="Unsupported"):
            extract_document(raw_bytes=b"#!/bin/sh", document_name="run.sh", relative_path="run.sh")
        with pytest.raises(DocumentExtractionError, match="exceeds"):
            extract_document(
                raw_bytes=b"%PDF-1.4 " + b"x" * 2048,
                document_name="big.pdf",
                relative_path="big.pdf",
                max_file_bytes=512,
            )

        # Corrupted / truncated PDF
        with pytest.raises(DocumentExtractionError, match="malformed"):
            extract_document(
                raw_bytes=b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\ntruncated",
                document_name="broken.pdf",
                relative_path="broken.pdf",
            )

        # Encrypted PDF
        encrypted = _build_pdf_bytes(["Secret PDF content."], password="secret-password")
        with pytest.raises(DocumentExtractionError, match="Encrypted"):
            extract_document(raw_bytes=encrypted, document_name="enc.pdf", relative_path="enc.pdf")

        # Scanned / blank zero-text PDF
        blank_pdf = _build_pdf_bytes([""])
        with pytest.raises(DocumentExtractionError, match="no extractable text"):
            extract_document(raw_bytes=blank_pdf, document_name="scan.pdf", relative_path="scan.pdf")

        # Exceeds max_pages
        many_pages = _build_pdf_bytes(["Page 1 text.", "Page 2 text.", "Page 3 text."])
        with pytest.raises(DocumentExtractionError, match="exceeding max_pages"):
            extract_document(
                raw_bytes=many_pages,
                document_name="long.pdf",
                relative_path="long.pdf",
                max_pages=2,
            )

    def test_rejects_docx_zip_bomb_xxe_macros_traversal_and_malformed(self) -> None:
        valid_docx = _build_docx_bytes(headings_and_paragraphs=[("Intro", "Valid DOCX body text.")])
        with zipfile.ZipFile(io.BytesIO(valid_docx), "r") as zf:
            base_entries = {name: zf.read(name) for name in zf.namelist()}

        # Non-zip / corrupt
        with pytest.raises(DocumentExtractionError, match="Malformed DOCX"):
            extract_document(
                raw_bytes=b"PK fake corrupted docx",
                document_name="bad.docx",
                relative_path="bad.docx",
            )

        # Missing word/document.xml
        missing_doc = {k: v for k, v in base_entries.items() if k != "word/document.xml"}
        with pytest.raises(DocumentExtractionError, match="word/document.xml"):
            extract_document(
                raw_bytes=_repack_zip_bytes(missing_doc),
                document_name="nodoc.docx",
                relative_path="nodoc.docx",
            )

        # Macro binary rejected
        with_macros = dict(base_entries)
        with_macros["word/vbaProject.bin"] = b"\x00\x01macro"
        with pytest.raises(DocumentExtractionError, match="Macro-enabled"):
            extract_document(
                raw_bytes=_repack_zip_bytes(with_macros),
                document_name="macro.docx",
                relative_path="macro.docx",
            )

        # Zip path traversal entry rejected
        with_traversal = dict(base_entries)
        with_traversal["../outside.txt"] = b"escape"
        with pytest.raises(DocumentExtractionError, match="Unsafe ZIP member"):
            extract_document(
                raw_bytes=_repack_zip_bytes(with_traversal),
                document_name="trav.docx",
                relative_path="trav.docx",
            )

        # XXE DOCTYPE/ENTITY marker rejected
        with_xxe = dict(base_entries)
        with_xxe["word/document.xml"] = (
            b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><w:document/>'
        )
        with pytest.raises(DocumentExtractionError, match="Disallowed XML"):
            extract_document(
                raw_bytes=_repack_zip_bytes(with_xxe),
                document_name="xxe.docx",
                relative_path="xxe.docx",
            )

        # Zip bomb / extreme compression ratio rejected
        with_bomb = dict(base_entries)
        with_bomb["word/padding.xml"] = b"<pad>" + (b"A" * 600_000) + b"</pad>"
        with pytest.raises(DocumentExtractionError, match="compression ratio|uncompressed size"):
            extract_document(
                raw_bytes=_repack_zip_bytes(with_bomb),
                document_name="bomb.docx",
                relative_path="bomb.docx",
            )

        # Blank DOCX with no extractable text rejected
        empty_docx = _build_docx_bytes(headings_and_paragraphs=[(None, "   ")])
        with pytest.raises(DocumentExtractionError, match="no extractable text"):
            extract_document(
                raw_bytes=empty_docx,
                document_name="empty.docx",
                relative_path="empty.docx",
            )


class TestDocumentServerAndSkillIntegration:
    def test_repository_executor_indexes_pdf_docx_and_skips_corrupt_files(
        self,
        tmp_path: Path,
    ) -> None:
        repo = tmp_path / "docs"
        repo.mkdir()

        (repo / "Remote_Guide.pdf").write_bytes(
            _build_pdf_bytes(
                ["Core collaboration hours are 10 AM to 4 PM across engineering teams."],
                subject="remote work",
            )
        )
        (repo / "Incident_Runbook.docx").write_bytes(
            _build_docx_bytes(
                headings_and_paragraphs=[
                    ("Severity One", "Notify the on-call incident commander within 15 minutes.")
                ]
            )
        )
        (repo / "Corrupt.pdf").write_bytes(b"%PDF-1.4 corrupt")
        (repo / "Bad_Macro.docx").write_bytes(
            _repack_zip_bytes(
                {
                    "word/document.xml": b"<w:document/>",
                    "word/vbaProject.bin": b"macro",
                }
            )
        )

        executor = DocumentRepositoryExecutor(root_dir=repo, is_synthetic=False)
        listed = executor.list_documents()
        assert listed["count"] == 2
        docs_by_name = {d["document_name"]: d for d in listed["documents"]}
        assert set(docs_by_name) == {"Incident_Runbook.docx", "Remote_Guide.pdf"}
        assert docs_by_name["Remote_Guide.pdf"]["page_count"] == 1
        assert docs_by_name["Incident_Runbook.docx"]["policy_topic"] is None

        pdf_hits = executor.search_documents(search_query="collaboration hours")
        assert pdf_hits["count"] == 1
        pdf_rec = DocumentExcerptRecord.model_validate(pdf_hits["excerpts"][0])
        assert pdf_rec.document_name == "Remote_Guide.pdf"
        assert pdf_rec.page_number == 1
        assert pdf_rec.chunk_id is not None and CHUNK_ID_RE.match(pdf_rec.chunk_id)
        assert pdf_rec.source_citation is not None and "#p1" in pdf_rec.source_citation
        assert pdf_rec.is_synthetic is False

        docx_hits = executor.search_documents(search_query="incident commander")
        assert docx_hits["count"] == 1
        docx_rec = DocumentExcerptRecord.model_validate(docx_hits["excerpts"][0])
        assert docx_rec.document_name == "Incident_Runbook.docx"
        assert docx_rec.section == "Severity One"
        assert docx_rec.policy_topic is None

    def test_document_skill_preserves_citation_for_real_documents(self) -> None:
        citation = "docs:Remote_Guide.pdf#p1 (Page 1) [CHK-" + ("A" * 32) + "]"

        class _StubProvider:
            async def search_documents(
                self,
                *,
                policy_topic: str | None = None,
                document_name: str | None = None,
                search_query: str | None = None,
            ) -> list[dict[str, Any]]:
                del policy_topic, document_name, search_query
                return [
                    {
                        "document_name": "Remote_Guide.pdf",
                        "section": "Page 1",
                        "policy_topic": None,
                        "excerpt": "Core collaboration hours are 10 AM to 4 PM.",
                        "relevance_score": 0.91,
                        "is_synthetic": False,
                        "document_id": compute_document_id("Remote_Guide.pdf"),
                        "chunk_id": "CHK-" + ("A" * 32),
                        "chunk_index": 0,
                        "page_number": 1,
                        "char_start": 0,
                        "char_end": 42,
                        "source_citation": citation,
                        "content_sha256": "d" * 64,
                    }
                ]

        skill = DocumentSkill(_StubProvider())
        result = asyncio.run(
            skill.execute(
                DocumentSkillInput(operation="search_documents", search_query="collaboration hours"),
                ExecutionContext(request_id="req-7a", granted_permissions=frozenset(["documents:read"])),
            )
        )
        assert result.is_synthetic is False
        assert result.sources == [citation]
        assert result.data["excerpts"][0]["policy_topic"] is None

    def test_runtime_wires_stage7a_doc_limits_to_mcp_env(self, tmp_path: Path) -> None:
        settings = Settings(
            _env_file=None,
            mcp_docs_root_dir=str(tmp_path),
            mcp_docs_max_pages=42,
            retrieval_chunk_size_chars=650,
            retrieval_chunk_overlap_chars=80,
            mcp_database_url="postgresql://readonly_user:pass@localhost/db",
            mcp_api_base_url="https://api.example.com",
            mcp_api_allowed_hosts=["api.example.com"],
        )
        configs = {cfg.name: cfg for cfg in build_mcp_server_configs(settings)}
        doc_env = configs["document_server"].env
        assert doc_env["MCP_DOCS_MAX_PAGES"].get_secret_value() == "42"
        assert doc_env["RETRIEVAL_CHUNK_SIZE_CHARS"].get_secret_value() == "650"
        assert doc_env["RETRIEVAL_CHUNK_OVERLAP_CHARS"].get_secret_value() == "80"

    def test_stdio_document_server_roundtrip_with_pdf_and_docx(self, tmp_path: Path) -> None:
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "Travel_Policy.pdf").write_bytes(
            _build_pdf_bytes(
                [
                    "Page one covers domestic rail reimbursement limits.",
                    "Page two states flight bookings require manager approval.",
                ],
                subject="travel policy",
            )
        )
        (docs_dir / "Vendor_Guide.docx").write_bytes(
            _build_docx_bytes(
                headings_and_paragraphs=[
                    ("Onboarding", "Vendors must submit compliance attestation yearly.")
                ]
            )
        )

        async def _run() -> None:
            manager = MCPClientManager(
                servers=[
                    MCPServerConfig(
                        name="document_server",
                        command=sys.executable,
                        args=("-m", "app.mcp.servers.document_server"),
                        cwd=str(_BACKEND_DIR),
                        env={
                            "MCP_DOCS_ROOT_DIR": str(docs_dir),
                            "MCP_DOCS_MAX_PAGES": "20",
                            "RETRIEVAL_CHUNK_SIZE_CHARS": "400",
                            "RETRIEVAL_CHUNK_OVERLAP_CHARS": "50",
                        },
                    )
                ],
                allowlist=build_default_mcp_allowlist(),
            )
            await manager.startup()
            try:
                ctx = ExecutionContext(
                    request_id="stage7a-stdio",
                    granted_permissions=frozenset(["documents:read"]),
                )
                listed = await manager.call_tool("document_server", "doc_list_documents", {}, ctx)
                assert listed.data["count"] == 2
                by_name = {d["document_name"]: d for d in listed.data["documents"]}
                assert by_name["Travel_Policy.pdf"]["page_count"] == 2
                assert by_name["Vendor_Guide.docx"]["policy_topic"] is None

                pdf_search = await manager.call_tool(
                    "document_server",
                    "doc_search_documents",
                    {"search_query": "flight bookings manager approval"},
                    ctx,
                )
                assert pdf_search.data["count"] == 1
                rec = DocumentExcerptRecord.model_validate(pdf_search.data["excerpts"][0])
                assert rec.document_name == "Travel_Policy.pdf"
                assert rec.page_number == 2
                assert rec.chunk_id is not None and CHUNK_ID_RE.match(rec.chunk_id)
                assert rec.source_citation is not None and "#p2" in rec.source_citation

                docx_search = await manager.call_tool(
                    "document_server",
                    "doc_search_documents",
                    {"search_query": "compliance attestation"},
                    ctx,
                )
                assert docx_search.data["count"] == 1
                docx_rec = DocumentExcerptRecord.model_validate(docx_search.data["excerpts"][0])
                assert docx_rec.document_name == "Vendor_Guide.docx"
                assert docx_rec.section == "Onboarding"
            finally:
                await manager.shutdown()

        asyncio.run(_run())
