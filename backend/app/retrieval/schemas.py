"""Typed schemas and deterministic ID/citation helpers for Phase 7 document retrieval."""

from __future__ import annotations

import hashlib
import re
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ALLOWED_DOCUMENT_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".docx", ".md", ".txt", ".json"})
DEFAULT_SECTION_NAME = "Document"

CHUNK_ID_RE = re.compile(r"^CHK-[0-9A-F]{32}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_DOC_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://intent-mcp-chatbot.local/documents")


class DocumentExtractionError(ValueError):
    """Raised when a document cannot be safely extracted, parsed, or validated."""


def compute_document_id(relative_path: str) -> str:
    """Compute a deterministic UUIDv5 identifier from a canonical repo-relative POSIX path."""
    cleaned = relative_path.strip().lstrip("/")
    if not cleaned:
        raise ValueError("relative_path must be non-empty.")
    return str(uuid.uuid5(_DOC_ID_NAMESPACE, cleaned))


def compute_chunk_id(*, document_id: str, file_sha256: str, chunk_index: int) -> str:
    """Compute a deterministic 128-bit SHA-256 chunk ID (CHK-<32 uppercase hex chars>)."""
    payload = f"{document_id}:{file_sha256}:{chunk_index}".encode("utf-8")
    digest_128 = hashlib.sha256(payload).hexdigest()[:32].upper()
    return f"CHK-{digest_128}"


def format_source_citation(
    *,
    document_name: str,
    section: str,
    chunk_id: str,
    page_number: int | None = None,
    is_synthetic: bool = False,
) -> str:
    """Format a stable citation string tying document, page/section, and chunk_id together."""
    prefix = "synthetic_demo_docs" if is_synthetic else "docs"
    if page_number is not None:
        return f"{prefix}:{document_name}#p{page_number} ({section}) [{chunk_id}]"
    return f"{prefix}:{document_name} ({section}) [{chunk_id}]"


class ExtractedSegment(BaseModel):
    """One extracted logical section/page text unit prior to chunking."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    section: str = Field(default=DEFAULT_SECTION_NAME, min_length=1, max_length=200)
    page_number: int | None = Field(default=None, ge=1)
    text: str = Field(min_length=1)


class ExtractedDocument(BaseModel):
    """Structured normalized document produced by Stage 7A extractors."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: str = Field(min_length=1, max_length=64)
    document_name: str = Field(min_length=1, max_length=255)
    relative_path: str = Field(min_length=1, max_length=512)
    extension: Literal[".pdf", ".docx", ".md", ".txt", ".json"]
    policy_topic: str | None = Field(default=None, max_length=200)
    file_sha256: str
    size_bytes: int = Field(gt=0)
    page_count: int | None = Field(default=None, ge=1)
    segments: list[ExtractedSegment] = Field(min_length=1)
    is_synthetic: bool = True

    @field_validator("file_sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        lowered = value.strip().lower()
        if not _SHA256_HEX_RE.match(lowered):
            raise ValueError("file_sha256 must be a 64-character hex string.")
        return lowered


class DocumentChunk(BaseModel):
    """Deterministic text chunk with full document, page/section, offset, and citation provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    chunk_id: str
    document_id: str = Field(min_length=1, max_length=64)
    document_name: str = Field(min_length=1, max_length=255)
    relative_path: str = Field(min_length=1, max_length=512)
    chunk_index: int = Field(ge=0)
    page_number: int | None = Field(default=None, ge=1)
    section: str = Field(default=DEFAULT_SECTION_NAME, min_length=1, max_length=200)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    text: str = Field(min_length=1)
    content_sha256: str
    policy_topic: str | None = Field(default=None, max_length=200)
    source_citation: str = Field(min_length=1, max_length=500)
    is_synthetic: bool = True

    @field_validator("chunk_id")
    @classmethod
    def validate_chunk_id(cls, value: str) -> str:
        if not CHUNK_ID_RE.match(value):
            raise ValueError("chunk_id must match CHK-<32 uppercase hex chars>.")
        return value

    @field_validator("content_sha256")
    @classmethod
    def validate_content_sha256(cls, value: str) -> str:
        lowered = value.strip().lower()
        if not _SHA256_HEX_RE.match(lowered):
            raise ValueError("content_sha256 must be a 64-character hex string.")
        return lowered
