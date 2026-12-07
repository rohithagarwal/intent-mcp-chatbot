const CHUNK_ID_RE = /^CHK-[0-9A-F]{32}$/;

// Matches: docs:<doc>#p<page> (<section>) [CHK-...] OR synthetic_demo_docs:<doc> (<section>) [CHK-...]
const DOCUMENT_CITATION_RE =
  /^(docs|synthetic_demo_docs):(.+?)(?:#p([1-9]\d*))?\s+\((.+)\)(?:\s+\[(CHK-[0-9A-F]{32})\])?$/;

export interface ParsedSourceAttribution {
  raw: string;
  kind: "document" | "other";
  isSynthetic: boolean;
  documentName: string | null;
  pageNumber: number | null;
  section: string | null;
  chunkId: string | null;
}

/**
 * Parse backend citation strings cleanly while always preserving the verbatim `raw`
 * citation string emitted by the backend.
 */
export function parseSourceAttribution(rawSource: string): ParsedSourceAttribution {
  const match = DOCUMENT_CITATION_RE.exec(rawSource.trim());
  if (!match) {
    const lower = rawSource.toLowerCase();
    return {
      raw: rawSource,
      kind: "other",
      isSynthetic: lower.startsWith("synthetic_"),
      documentName: null,
      pageNumber: null,
      section: null,
      chunkId: null,
    };
  }

  const [, prefix, docName, pageStr, section, maybeChunkId] = match;
  const pageNumber = pageStr ? Number.parseInt(pageStr, 10) : null;
  const chunkId = maybeChunkId && CHUNK_ID_RE.test(maybeChunkId) ? maybeChunkId : null;

  return {
    raw: rawSource,
    kind: "document",
    isSynthetic: prefix === "synthetic_demo_docs",
    documentName: docName ?? null,
    pageNumber: Number.isFinite(pageNumber) ? pageNumber : null,
    section: section ?? null,
    chunkId,
  };
}

export function isValidChunkId(value: string): boolean {
  return CHUNK_ID_RE.test(value);
}
