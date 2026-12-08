# 12 — RAG and Retrieval Pipeline

> **Goal:** Follow the complete Retrieval-Augmented Generation (RAG) lifecycle — from offline chunk ingestion & embedding in Neon `pgvector`, to online pre-embedding guardrails and hybrid vector + lexical search.

---

## 1. Two-Stage RAG Architecture Diagram (Ingestion + Runtime Search)

```mermaid
flowchart TB
    subgraph Offline["Stage A: Offline Admin Ingestion (scripts/ingest_documents.py)"]
        Files["Docs on Disk (backend/data/documents)"] --> Extract["extract_document() (NFKC normalize, ZIP/PDF guards)"]
        Extract --> Chunk["chunk_document() (size=900 chars, overlap=150 chars, CHK-<32hex>)"]
        Chunk --> EmbedDoc["LLMService.embed_texts(RETRIEVAL_DOCUMENT, tokens<=2000, L2-norm)"]
        EmbedDoc --> AdminDB["AdminDocumentIngestionRepository (NEON_ADMIN_DATABASE_URL, pg_advisory_xact_lock)"]
        AdminDB --> Tables[("Neon: documents + document_chunks (vector 1536, HNSW, GIN FTS)")]
    end

    subgraph Online["Stage B: Online Query Retrieval (document_server MCP)"]
        Q["policy_topic + search_query"] --> PreGate["DocumentQueryEmbedder -> Guardrails.sanitize_embedding_inputs()"]
        PreGate -->|"Secrets blocked; PII masked"| EmbedQ["LLMService.embed_texts(RETRIEVAL_QUERY, gemini-embedding-001)"]
        EmbedQ --> Vec["ReadOnlyVectorRepo.search_similar_chunks() (1 - cosine_dist, HNSW, weight=0.70)"]
        Q --> Lex["ReadOnlyVectorRepo.search_lexical_chunks() (GIN tsvector + ILIKE, weight=0.30)"]
        Vec --> Fuse["Weighted Score Fusion + Top-K Selection (<=10 excerpts)"]
        Lex --> Fuse
        Fuse --> Excerpts["DocumentExcerptRecord list with canonical CHK-* citations"]
    end
```

---

## 2. Offline Ingestion Pipeline (`backend/app/retrieval/` & `scripts/ingest_documents.py`)

Runtime containers **never** write to Postgres or chunk/embed files on the fly. All document indexing runs manually or in CI via:
```powershell
python backend/scripts/ingest_documents.py --apply-schema --is-synthetic --prune
```

### Key Ingestion Mechanics (`retrieval/ingestion.py`, 697 lines)
1. **Normalized Text (`normalizer.py:L17-59`):** Applies Unicode NFKC normalization, strips UTF-8 BOM `\ufeff`, normalizes line endings, removes ASCII control chars, repairs hyphenated line breaks (`word-\nnext`), and truncates section/topic labels to `200` chars.
2. **Boundary-Aware Overlapping Chunker (`chunker.py:L18-131`):**
   - Slices segments using window `chunk_size=900` chars and `chunk_overlap=150` chars (`L111-112` in `config.py`).
   - `_find_clean_split_end()` (`L118-131`) prefers breaking on paragraphs (`\n\n+`), sentences (`[.!?]\s+`), or whitespace in the second half of the window rather than chopping words in half.
   - Assigns deterministic IDs ([`retrieval/schemas.py:L24-51`](../../backend/app/retrieval/schemas.py#L24-L51)):
     - `document_id`: UUIDv5 derived from normalized `relative_path`.
     - `chunk_id`: `"CHK-" + sha256(f"{document_id}:{file_sha256}:{chunk_index}")[:32].upper()`.
     - `source_citation`: e.g., `"synthetic_demo_docs:Synthetic_Company_Leave_Policy.md (Section 4.2 - Annual & Earned Leave Eligibility) [CHK-...]"`.
3. **Incremental Change & Rename Detection (`ingestion.py:L48-56`, `L328-505`):** Computes a `pipeline_fingerprint` hashing chunk size, overlap, normalizer version, and embedding model/dimensions. Unchanged files are skipped; 1:1 SHA-256 renames replace cleanly!
4. **Transaction Advisory Locking & TOCTOU Re-Check (`vector_store.py:L465-647`, `ingestion.py:L599-628`):** `replace_document_and_chunks()` acquires deterministic sorted `pg_advisory_xact_lock` locks, re-hashes the file on disk before commit, verifies `is_synthetic` partition equality, upserts `documents`, swaps chunks atomically (`ON DELETE CASCADE` FK), and supports safe `--prune` (only when `inventory_complete=True`).

---

## 3. PostgreSQL + `pgvector` Schema (`backend/db/document_retrieval_schema.sql`)

- **`documents` (`L7-26`):** Stores document identity, `file_sha256`, `pipeline_fingerprint`, `embedding_model`, `embedding_dimensions = 1536`, `chunk_count`, and `is_synthetic`.
- **`document_chunks` (`L28-46`):** Stores chunk text, `section`, `page_number`, `char_start`/`char_end`, `source_citation`, `content_sha256`, `is_synthetic`, and `embedding vector(1536) NOT NULL` (`CHK-` regex constraint enforced by Postgres).
- **Dual Indexes (`L48-77`):**
  - `idx_document_chunks_embedding_hnsw`: HNSW index using `vector_cosine_ops` (`<=>`).
  - `idx_document_chunks_fts`: GIN full-text index over `to_tsvector('simple', COALESCE(document_name,'') || ' ' || COALESCE(policy_topic,'') || ' ' || COALESCE(section,'') || ' ' || COALESCE(content,''))`.

---

## 4. Online Query Embedding & Hybrid Retrieval

### Step 1: Fail-Closed Pre-Embedding Guardrail (`retrieval/query_embedder.py:L39-88`)
Before sending user search phrases to Google's embedding endpoint (`gemini-embedding-001`), `DocumentQueryEmbedder.embed_query()` calls `guardrails.sanitize_embedding_inputs(...)` ([`guardrails/service.py:L571-634`](../../backend/app/guardrails/service.py#L571-L634)):
- Blocks secrets with `GuardrailEmbeddingBlockedError`!
- Strips injected directives.
- Masks PII using **`_strict_external_pii_redactor`** (`allow_synthetic_demo_emails=False`) so not even synthetic emails leak to the embedding API!
- Formats `"Topic: {policy_topic}\n{search_query}"` and generates a `1536`-dim L2-normalized vector (`task_type="RETRIEVAL_QUERY"`).

### Step 2: Lexical vs. Semantic Search (`vector_store.py:L958-1059`)

| Dimension | Semantic Search (`search_similar_chunks`, `L958-990`) | Lexical Search (`search_lexical_chunks`, `L992-1059`) |
|---|---|---|
| **How it matches** | Cosine distance `embedding <=> %s::vector` via HNSW index (cosine similarity `1 - distance`) | `to_tsvector('simple', ...)` `@@` `plainto_tsquery('simple', ...)` + escaped `ILIKE` match |
| **Strength** | Finds synonyms/paraphrases (*"vacation days"* matches *"Annual & Earned Leave Eligibility"*) | Finds exact identifiers, section numbers (*"Section 2.1"*), policy names, and rare acronyms |
| **Default Weight (`config.py:L71-72`)** | `retrieval_semantic_weight = 0.70` | `retrieval_lexical_weight = 0.30` |

Notice why blending both (`0.70` semantic + `0.30` lexical) beats pure vector search: exact clause numbers like `Section 2.1` or specific names like `PRJ-201` remain top-ranked even when semantic distances cluster closely together across small policy documents!

**Next:** [13 — Guardrails and Security Architecture](13-guardrails-and-security.md)
