# 11 — Document MCP Server & Filesystem Sandbox

> **Goal:** Understand how `document_server.py` enforces a symlink-proof, TOCTOU-hardened read-only document sandbox alongside hybrid Neon vector + lexical search.

---

## 1. Responsibilities & Tools (`backend/app/mcp/servers/document_server.py`)

`document_server` exposes **two read-only MCP tools** (`L763-L824`) and one internal probe:
- `doc_list_documents(include_synthetic?: bool)` — Lists approved documents (extensions `.pdf`, `.docx`, `.md`, `.txt`, `.json`) discovered inside `MCP_DOCS_ROOT_DIR`.
- `doc_search_documents(policy_topic?, document_name?, search_query?, top_k?, include_synthetic?)` — Runs async hybrid semantic + lexical retrieval (`asearch_documents()`) when Postgres + Gemini embeddings are enabled, or local lexical fallback (`search_documents()`).
- Resource `internal://readiness/pool` — Internal pool health probe invoked exclusively by `/health/ready`.

---

## 2. Filesystem Sandbox & Symlink / TOCTOU Protection (`L61-L210`)

Even in Docker where `../backend/data/documents` is bind-mounted read-only (`:ro`), `document_server.py` treats filesystem access with strict security paranoia:

1. **Root Validation (`validate_docs_root_dir`, `L168-L183`):** Confirms `MCP_DOCS_ROOT_DIR` exists, is a regular directory (not a symlink or reparse point), and resolves cleanly.
2. **Filter Path Traversal Guard (`_normalize_doc_filter`, `L186-L210`):** When `forbid_paths=True` (applied to `document_name`), rejects `..`, `/`, `\`, `:`, and `\x00` null bytes before checking DB or files.
3. **Hidden File & Containment Checks (`_scan_repository`, `L350-L435`):** Skips dotfiles (`.*`), rejects symlinks/reparse points, and verifies both `resolved.is_relative_to(resolved_root)` and `os.path.commonpath(...)`.
4. **Symlink & Reparse Point Chain Check (`_is_reparse_or_symlink_stat` `L61-67`, `_verify_parent_chain_non_symlink` `L70-85`):** Inspects `stat.S_ISLNK` (POSIX) AND `stat.FILE_ATTRIBUTE_REPARSE_POINT` (Windows junctions/symlinks) across every directory segment from `root` down to the target file.
5. **TOCTOU-Safe Descriptor Open (`_safe_open_and_read_file`, `L88-L165`):**
   - Stats the file first (`lstat_before`).
   - On POSIX, walks segments using `os.open(..., dir_fd=..., O_DIRECTORY | O_NOFOLLOW)` and opens the file with `O_RDONLY | O_BINARY | O_NOFOLLOW`.
   - Calls `os.fstat(fd)` verifying `S_ISREG`, `0 < size <= max_file_bytes` (`262,144` bytes), and exact `(st_dev, st_ino)` match with `lstat_before`.
   - Re-checks `os.lstat(entry_path)` after opening to catch atomic swap races on platforms lacking `O_NOFOLLOW` (such as Windows), and reads at most `max_file_bytes + 1` bytes.

---

## 3. Document Parsing Security Limits (`backend/app/retrieval/extractors.py`)

Every file loaded from disk passes through `extract_document()` (`L42-L107`), which enforces format-specific abuse defenses:

| Format | Extractor Helper | Security & Parsing Controls |
|---|---|---|
| **PDF** (`.pdf`) | `_extract_pdf()` (`L110-184`) | Checks `%PDF-d.d` magic bytes in first `1024` bytes; rejects encrypted PDFs; enforces `max_pages <= 100`; rejects zero-text (scanned/image-only) PDFs; detects `Section`/`Chapter` headings in first 5 lines per page. |
| **DOCX** (`.docx`) | `_validate_docx_archive()` + `_extract_docx()` (`L187-329`) | Validates ZIP archive: `<= 500` entries; blocks `..`, leading `/`, `\`; blocks VBA macros (`vbaproject*.bin`); requires `word/document.xml`; caps total uncompressed XML (`min(max_file_bytes * 20, 10 MiB)`); rejects compression ratios `> 50.0` (ZIP bombs); scans first `4096` bytes of `.xml`/`.rels` for `<!DOCTYPE`/`<!ENTITY` XXE declarations! |
| **Markdown / Text** (`.md`, `.txt`) | `_extract_markdown_or_text()` (`L332-388`) | Strict UTF-8 decode; reads `Topic:` metadata header; splits sections cleanly on `##`/`###` headings. |
| **JSON** (`.json`) | `_extract_json()` (`L391-457`) | Parses structured `policy_topic`, `sections[].excerpt` or `excerpt`, or falls back to clean serialized text. |

---

## 4. Dual Retrieval Execution Mode (`asearch_documents`, `L596-L760`)

At startup, `build_document_executor_from_env()` (`L827-L944`) rejects `NEON_ADMIN_DATABASE_URL` and wires:
- `vector_repo = ReadOnlyDocumentVectorRepository(...)` + lazy `DocumentQueryEmbedder` when `MCP_DOCS_VECTOR_ENABLED="true"`
- Bounded local corpus scan cache (`_scan_repository`) as fallback / local lexical source

When `asearch_documents()` runs:
1. If `vector_repo is None` (e.g., semantic disabled or offline mode), runs deterministic local lexical scoring (`search_documents`, `L567-594`).
2. Otherwise, calls `embed_query()` -> queries both **`search_similar_chunks()` (`pgvector` HNSW cosine)** and **`search_lexical_chunks()` (`to_tsvector` + `ILIKE`)** + local disk lexical scores, then fuses results deterministically (detailed in [Chapter 12](12-rag-and-retrieval.md)).

**Next:** [12 — RAG and Retrieval Pipeline](12-rag-and-retrieval.md)
