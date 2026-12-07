"""Text and metadata normalizers for Stage 7A document extraction."""

from __future__ import annotations

import re
import unicodedata

from app.retrieval.schemas import DEFAULT_SECTION_NAME

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HYPHEN_LINEBREAK_RE = re.compile(r"([A-Za-z])-\n([a-z])")
_INLINE_WHITESPACE_RE = re.compile(r"[^\S\n]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_ALL_WHITESPACE_RE = re.compile(r"\s+")


def normalize_extracted_text(raw_text: str) -> str:
    """Normalize extracted text with NFKC, line-ending cleanup, and hyphen-wrap repair."""
    if not raw_text:
        return ""
    text = unicodedata.normalize("NFKC", raw_text)
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS_RE.sub(" ", text)
    text = _HYPHEN_LINEBREAK_RE.sub(r"\1\2", text)
    lines = [_INLINE_WHITESPACE_RE.sub(" ", line).strip() for line in text.split("\n")]
    joined = "\n".join(lines)
    joined = _MULTI_NEWLINE_RE.sub("\n\n", joined)
    return joined.strip()


def normalize_section_title(
    title: str | None,
    *,
    default: str = DEFAULT_SECTION_NAME,
    max_length: int = 200,
) -> str:
    """Normalize a heading/section label or fall back deterministically to 'Document'."""
    if title is None:
        return default
    cleaned = unicodedata.normalize("NFKC", str(title))
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = _ALL_WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return default
    if len(cleaned) > max_length:
        return cleaned[:max_length].rstrip() or default
    return cleaned


def normalize_optional_topic(topic: str | None, *, max_length: int = 200) -> str | None:
    """Normalize optional document policy_topic metadata; preserve None if absent."""
    if topic is None:
        return None
    cleaned = unicodedata.normalize("NFKC", str(topic))
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = _ALL_WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:max_length].rstrip() or None
