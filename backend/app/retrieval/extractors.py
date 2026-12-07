"""Safe PDF, DOCX, Markdown, TXT, and JSON document extractors with abuse limits."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from docx import Document as DocxDocument
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.retrieval.normalizer import (
    normalize_extracted_text,
    normalize_optional_topic,
    normalize_section_title,
)
from app.retrieval.schemas import (
    ALLOWED_DOCUMENT_EXTENSIONS,
    DEFAULT_SECTION_NAME,
    DocumentExtractionError,
    ExtractedDocument,
    ExtractedSegment,
    compute_document_id,
)

_MAX_ZIP_ENTRIES = 500
_MAX_ZIP_COMPRESSION_RATIO = 50.0
_MAX_DOCX_XML_TOTAL_BYTES = 10 * 1024 * 1024
_PDF_MAGIC_RE = re.compile(rb"%PDF-\d\.\d")
_XML_DANGEROUS_DECL_RE = re.compile(rb"<!(?:ENTITY|DOCTYPE)\b", re.IGNORECASE)
_PDF_SECTION_LINE_RE = re.compile(
    r"^(?:section\s+\d+(?:\.\d+)*(?:\s*[-:]\s*.*)?|chapter\s+\d+(?:\s*[-:]\s*.*)?)$",
    re.IGNORECASE,
)


def extract_document(
    *,
    raw_bytes: bytes,
    document_name: str,
    relative_path: str,
    max_file_bytes: int = 262_144,
    max_pages: int = 100,
    explicit_policy_topic: str | None = None,
    is_synthetic: bool = True,
) -> ExtractedDocument:
    """Validate bounds/format and extract normalized sections/pages from an approved document."""
    if not raw_bytes:
        raise DocumentExtractionError(f"Document '{document_name}' is empty.")
    if len(raw_bytes) > max_file_bytes:
        raise DocumentExtractionError(
            f"Document '{document_name}' exceeds max_file_bytes ({max_file_bytes})."
        )

    ext = Path(document_name).suffix.lower()
    if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
        raise DocumentExtractionError(
            f"Unsupported document extension '{ext}' for '{document_name}'."
        )

    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    doc_id = compute_document_id(relative_path)
    page_count: int | None = None

    if ext == ".pdf":
        inferred_topic, page_count, segments = _extract_pdf(
            raw_bytes=raw_bytes,
            document_name=document_name,
            max_pages=max_pages,
        )
    elif ext == ".docx":
        inferred_topic, segments = _extract_docx(
            raw_bytes=raw_bytes,
            document_name=document_name,
            max_file_bytes=max_file_bytes,
        )
    elif ext == ".json":
        inferred_topic, segments = _extract_json(raw_bytes=raw_bytes, document_name=document_name)
    else:
        inferred_topic, segments = _extract_markdown_or_text(
            raw_bytes=raw_bytes,
            document_name=document_name,
        )

    if not segments:
        raise DocumentExtractionError(
            f"Document '{document_name}' yielded no extractable text content."
        )

    resolved_topic = normalize_optional_topic(explicit_policy_topic) or inferred_topic
    return ExtractedDocument(
        document_id=doc_id,
        document_name=document_name,
        relative_path=relative_path,
        extension=ext,  # type: ignore[arg-type]
        policy_topic=resolved_topic,
        file_sha256=file_sha256,
        size_bytes=len(raw_bytes),
        page_count=page_count,
        segments=segments,
        is_synthetic=is_synthetic,
    )


def _extract_pdf(
    *,
    raw_bytes: bytes,
    document_name: str,
    max_pages: int,
) -> tuple[str | None, int, list[ExtractedSegment]]:
    if not _PDF_MAGIC_RE.search(raw_bytes[:1024]):
        raise DocumentExtractionError(f"Malformed PDF header in '{document_name}'.")

    try:
        reader = PdfReader(io.BytesIO(raw_bytes), strict=False)
        if reader.is_encrypted:
            raise DocumentExtractionError(
                f"Encrypted PDF '{document_name}' cannot be extracted without decryption policy."
            )
        num_pages = len(reader.pages)
    except DocumentExtractionError:
        raise
    except (PdfReadError, Exception) as exc:
        raise DocumentExtractionError(
            f"Failed to read PDF '{document_name}': malformed binary structure."
        ) from exc

    if num_pages <= 0:
        raise DocumentExtractionError(f"PDF '{document_name}' has no pages.")
    if num_pages > max_pages:
        raise DocumentExtractionError(
            f"PDF '{document_name}' has {num_pages} pages, exceeding max_pages={max_pages}."
        )

    inferred_topic: str | None = None
    try:
        meta = reader.metadata
        if meta is not None:
            inferred_topic = normalize_optional_topic(getattr(meta, "subject", None))
    except Exception:  # noqa: BLE001 - metadata absence or corruption must not bypass page checks
        inferred_topic = None

    segments: list[ExtractedSegment] = []
    active_section = DEFAULT_SECTION_NAME
    for page_idx, page in enumerate(reader.pages):
        try:
            raw_page_text = page.extract_text() or ""
        except Exception as exc:
            raise DocumentExtractionError(
                f"Failed extracting text from PDF '{document_name}' page {page_idx + 1}."
            ) from exc

        normalized = normalize_extracted_text(raw_page_text)
        if not normalized:
            continue

        lines = normalized.splitlines()
        detected_heading: str | None = None
        for line in lines[:5]:
            candidate = line.strip()
            if _PDF_SECTION_LINE_RE.match(candidate):
                detected_heading = normalize_section_title(candidate)
                break
        if detected_heading is not None:
            active_section = detected_heading

        segments.append(
            ExtractedSegment(
                section=active_section,
                page_number=page_idx + 1,
                text=normalized,
            )
        )

    if not segments:
        raise DocumentExtractionError(
            f"PDF '{document_name}' contains no extractable text (possibly image-only/scanned)."
        )
    return inferred_topic, num_pages, segments


def _validate_docx_archive(
    raw_bytes: bytes,
    *,
    document_name: str,
    max_file_bytes: int,
) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r")
    except zipfile.BadZipFile as exc:
        raise DocumentExtractionError(
            f"Malformed DOCX archive in '{document_name}'."
        ) from exc

    infos = zf.infolist()
    if not infos:
        zf.close()
        raise DocumentExtractionError(f"Empty DOCX archive in '{document_name}'.")
    if len(infos) > _MAX_ZIP_ENTRIES:
        zf.close()
        raise DocumentExtractionError(
            f"DOCX '{document_name}' exceeds maximum ZIP entry count ({_MAX_ZIP_ENTRIES})."
        )

    max_uncompressed = min(max_file_bytes * 20, _MAX_DOCX_XML_TOTAL_BYTES)
    total_uncompressed = 0
    has_document_xml = False

    for info in infos:
        name_lower = info.filename.lower()
        if ".." in info.filename or name_lower.startswith("/") or "\\" in info.filename:
            zf.close()
            raise DocumentExtractionError(
                f"Unsafe ZIP member path detected in DOCX '{document_name}'."
            )
        if name_lower == "word/vbaproject.bin" or name_lower.endswith(".bin"):
            if "vbaproject" in name_lower:
                zf.close()
                raise DocumentExtractionError(
                    f"Macro-enabled payload disallowed in DOCX '{document_name}'."
                )
        if name_lower == "word/document.xml":
            has_document_xml = True

        total_uncompressed += max(0, int(info.file_size))
        if total_uncompressed > max_uncompressed:
            zf.close()
            raise DocumentExtractionError(
                f"DOCX '{document_name}' uncompressed size exceeds safety budget."
            )
        compressed_size = max(1, int(info.compress_size))
        if info.file_size > 4096 and (info.file_size / compressed_size) > _MAX_ZIP_COMPRESSION_RATIO:
            zf.close()
            raise DocumentExtractionError(
                f"DOCX '{document_name}' rejected due to excessive ZIP compression ratio."
            )

        if name_lower.endswith((".xml", ".rels")):
            try:
                head_bytes = zf.read(info)[:4096]
            except Exception as exc:
                zf.close()
                raise DocumentExtractionError(
                    f"Corrupted XML entry inside DOCX '{document_name}'."
                ) from exc
            if _XML_DANGEROUS_DECL_RE.search(head_bytes):
                zf.close()
                raise DocumentExtractionError(
                    f"Disallowed XML entity/DOCTYPE declaration in DOCX '{document_name}'."
                )

    if not has_document_xml:
        zf.close()
        raise DocumentExtractionError(
            f"Invalid DOCX structure in '{document_name}': missing word/document.xml."
        )
    return zf


def _extract_docx(
    *,
    raw_bytes: bytes,
    document_name: str,
    max_file_bytes: int,
) -> tuple[str | None, list[ExtractedSegment]]:
    zf = _validate_docx_archive(
        raw_bytes,
        document_name=document_name,
        max_file_bytes=max_file_bytes,
    )
    zf.close()

    try:
        doc = DocxDocument(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise DocumentExtractionError(
            f"Failed parsing DOCX '{document_name}': invalid document XML."
        ) from exc

    inferred_topic: str | None = None
    try:
        subject = getattr(doc.core_properties, "subject", None)
        inferred_topic = normalize_optional_topic(subject)
    except Exception:  # noqa: BLE001
        inferred_topic = None

    segments: list[ExtractedSegment] = []
    current_section = DEFAULT_SECTION_NAME
    buffer: list[str] = []

    def _flush() -> None:
        combined = normalize_extracted_text("\n".join(buffer))
        if combined:
            segments.append(
                ExtractedSegment(
                    section=current_section,
                    page_number=None,
                    text=combined,
                )
            )
        buffer.clear()

    for para in doc.paragraphs:
        raw_p = normalize_extracted_text(para.text)
        if not raw_p:
            continue
        style_name = (getattr(para.style, "name", None) or "").strip().lower()
        if style_name.startswith("heading") or style_name == "title":
            _flush()
            current_section = normalize_section_title(raw_p)
            continue
        buffer.append(raw_p)

    for table in doc.tables:
        for row in table.rows:
            row_cells = [normalize_extracted_text(cell.text) for cell in row.cells]
            non_empty = [cell for cell in row_cells if cell]
            if non_empty:
                buffer.append(" | ".join(non_empty))

    _flush()
    if not segments:
        raise DocumentExtractionError(f"DOCX '{document_name}' contains no extractable text.")
    return inferred_topic, segments


def _extract_markdown_or_text(
    *,
    raw_bytes: bytes,
    document_name: str,
) -> tuple[str | None, list[ExtractedSegment]]:
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DocumentExtractionError(
            f"Document '{document_name}' is not valid UTF-8 text."
        ) from exc

    policy_topic: str | None = None
    segments: list[ExtractedSegment] = []
    current_section = DEFAULT_SECTION_NAME
    buffer: list[str] = []

    def _flush() -> None:
        normalized = normalize_extracted_text("\n".join(buffer))
        if normalized:
            segments.append(
                ExtractedSegment(
                    section=current_section,
                    page_number=None,
                    text=normalized,
                )
            )
        buffer.clear()

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line.lower().startswith("topic:") and policy_topic is None:
            candidate_topic = normalize_optional_topic(line.split(":", 1)[1])
            if candidate_topic:
                policy_topic = candidate_topic
            continue
        if line.startswith(("## ", "### ")):
            _flush()
            heading_text = line.lstrip("#").strip()
            current_section = normalize_section_title(heading_text)
            continue
        if line.startswith("# "):
            continue
        buffer.append(raw_line)

    _flush()
    if not segments:
        fallback = normalize_extracted_text(content)
        if fallback:
            segments.append(
                ExtractedSegment(
                    section=DEFAULT_SECTION_NAME,
                    page_number=None,
                    text=fallback,
                )
            )
    return policy_topic, segments


def _extract_json(
    *,
    raw_bytes: bytes,
    document_name: str,
) -> tuple[str | None, list[ExtractedSegment]]:
    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DocumentExtractionError(
            f"Document '{document_name}' is not valid UTF-8 JSON."
        ) from exc

    try:
        parsed: Any = json.loads(content)
    except json.JSONDecodeError as exc:
        raise DocumentExtractionError(
            f"Malformed JSON syntax in '{document_name}'."
        ) from exc

    if isinstance(parsed, dict):
        topic = normalize_optional_topic(
            str(parsed["policy_topic"]) if parsed.get("policy_topic") is not None else None
        )
        raw_sections = parsed.get("sections")
        if isinstance(raw_sections, list):
            extracted: list[ExtractedSegment] = []
            for item in raw_sections:
                if isinstance(item, dict) and item.get("excerpt"):
                    norm_text = normalize_extracted_text(str(item["excerpt"]))
                    if norm_text:
                        extracted.append(
                            ExtractedSegment(
                                section=normalize_section_title(
                                    str(item.get("section")) if item.get("section") else None
                                ),
                                page_number=item.get("page_number")
                                if isinstance(item.get("page_number"), int)
                                and item.get("page_number", 0) >= 1
                                else None,
                                text=norm_text,
                            )
                        )
            if extracted:
                return topic, extracted

        excerpt = parsed.get("excerpt")
        if isinstance(excerpt, str):
            norm_excerpt = normalize_extracted_text(excerpt)
            if norm_excerpt:
                sec = normalize_section_title(
                    str(parsed.get("section")) if parsed.get("section") else None
                )
                return topic, [ExtractedSegment(section=sec, page_number=None, text=norm_excerpt)]

        fallback = normalize_extracted_text(json.dumps(parsed, ensure_ascii=False))
        return topic, (
            [ExtractedSegment(section=DEFAULT_SECTION_NAME, page_number=None, text=fallback)]
            if fallback
            else []
        )

    fallback_any = normalize_extracted_text(json.dumps(parsed, ensure_ascii=False))
    return None, (
        [ExtractedSegment(section=DEFAULT_SECTION_NAME, page_number=None, text=fallback_any)]
        if fallback_any
        else []
    )
