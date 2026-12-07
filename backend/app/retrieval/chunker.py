"""Deterministic section- and page-aware chunker preserving citation provenance."""

from __future__ import annotations

import hashlib
import re

from app.retrieval.schemas import (
    DocumentChunk,
    ExtractedDocument,
    compute_chunk_id,
    format_source_citation,
)

_SPLIT_BOUNDARY_RE = re.compile(r"(?:\n\n+|(?<=[.!?])\s+|\s+)")


def chunk_document(
    doc: ExtractedDocument,
    *,
    chunk_size: int = 900,
    chunk_overlap: int = 150,
) -> list[DocumentChunk]:
    """Split normalized segments into deterministic, provenance-preserving chunks."""
    if chunk_size < 100:
        raise ValueError("chunk_size must be at least 100 characters.")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ValueError("chunk_overlap must satisfy 0 <= chunk_overlap < chunk_size.")

    chunks: list[DocumentChunk] = []
    chunk_idx = 0

    for segment in doc.segments:
        text = segment.text.strip()
        if not text:
            continue

        for char_start, char_end, slice_text in _slice_segment(
            text,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        ):
            chunk_id = compute_chunk_id(
                document_id=doc.document_id,
                file_sha256=doc.file_sha256,
                chunk_index=chunk_idx,
            )
            content_sha256 = hashlib.sha256(slice_text.encode("utf-8")).hexdigest()
            citation = format_source_citation(
                document_name=doc.document_name,
                section=segment.section,
                chunk_id=chunk_id,
                page_number=segment.page_number,
                is_synthetic=doc.is_synthetic,
            )
            chunks.append(
                DocumentChunk(
                    chunk_id=chunk_id,
                    document_id=doc.document_id,
                    document_name=doc.document_name,
                    relative_path=doc.relative_path,
                    chunk_index=chunk_idx,
                    page_number=segment.page_number,
                    section=segment.section,
                    char_start=char_start,
                    char_end=char_end,
                    text=slice_text,
                    content_sha256=content_sha256,
                    policy_topic=doc.policy_topic,
                    source_citation=citation,
                    is_synthetic=doc.is_synthetic,
                )
            )
            chunk_idx += 1

    return chunks


def _slice_segment(
    text: str,
    *,
    chunk_size: int,
    chunk_overlap: int,
) -> list[tuple[int, int, str]]:
    """Produce non-empty overlapping (char_start, char_end, text) spans within one segment."""
    total_len = len(text)
    if total_len <= chunk_size:
        return [(0, total_len, text)]

    spans: list[tuple[int, int, str]] = []
    start = 0
    while start < total_len:
        raw_end = min(total_len, start + chunk_size)
        end = raw_end
        if raw_end < total_len:
            end = _find_clean_split_end(text, start=start, candidate_end=raw_end)

        piece = text[start:end].strip()
        if piece:
            lead_trim = len(text[start:end]) - len(text[start:end].lstrip())
            actual_start = start + lead_trim
            actual_end = actual_start + len(piece)
            spans.append((actual_start, actual_end, piece))

        if end >= total_len:
            break

        next_start = max(start + 1, end - chunk_overlap)
        while next_start < total_len and text[next_start].isspace():
            next_start += 1
        if next_start <= start:
            next_start = start + 1
        start = next_start

    return spans


def _find_clean_split_end(text: str, *, start: int, candidate_end: int) -> int:
    """Prefer paragraph, sentence, or whitespace boundary within the trailing half of the window."""
    min_acceptable = start + max(1, (candidate_end - start) // 2)
    window = text[min_acceptable:candidate_end]

    for sep_pattern in (r"\n\n+", r"[.!?]\s+", r"\s+"):
        matches = list(re.finditer(sep_pattern, window))
        if matches:
            last = matches[-1]
            split_offset = last.end() if sep_pattern == r"[.!?]\s+" else last.start()
            resolved = min_acceptable + split_offset
            if resolved > start:
                return resolved
    return candidate_end
