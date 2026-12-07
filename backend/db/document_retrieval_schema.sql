-- Phase 7 Stage 7B-2: Neon PostgreSQL + pgvector Document Retrieval Schema
-- Executed ONLY via elevated admin credentials (NEON_ADMIN_DATABASE_URL).
-- Runtime application and MCP servers connect strictly with SELECT-only privileges (MCP_DATABASE_URL).

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    document_id          TEXT PRIMARY KEY,
    document_name        TEXT NOT NULL,
    relative_path        TEXT NOT NULL UNIQUE,
    extension            TEXT NOT NULL CHECK (extension IN ('.pdf', '.docx', '.md', '.txt', '.json')),
    policy_topic         TEXT NULL,
    file_sha256          TEXT NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
    pipeline_fingerprint TEXT NOT NULL CHECK (pipeline_fingerprint ~ '^[0-9a-f]{64}$'),
    pipeline_version     TEXT NOT NULL,
    chunk_size_chars     INTEGER NOT NULL CHECK (chunk_size_chars > 0),
    chunk_overlap_chars  INTEGER NOT NULL CHECK (chunk_overlap_chars >= 0 AND chunk_overlap_chars < chunk_size_chars),
    size_bytes           BIGINT NOT NULL CHECK (size_bytes > 0),
    page_count           INTEGER NULL CHECK (page_count IS NULL OR page_count > 0),
    embedding_model      TEXT NOT NULL,
    embedding_dimensions INTEGER NOT NULL CHECK (embedding_dimensions = 1536),
    chunk_count          INTEGER NOT NULL CHECK (chunk_count > 0),
    is_synthetic         BOOLEAN NOT NULL DEFAULT FALSE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS document_chunks (
    chunk_id             TEXT PRIMARY KEY CHECK (chunk_id ~ '^CHK-[0-9A-F]{32}$'),
    document_id          TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    document_name        TEXT NOT NULL,
    relative_path        TEXT NOT NULL,
    chunk_index          INTEGER NOT NULL CHECK (chunk_index >= 0),
    page_number          INTEGER NULL CHECK (page_number IS NULL OR page_number > 0),
    section              TEXT NOT NULL,
    policy_topic         TEXT NULL,
    content              TEXT NOT NULL,
    content_sha256       TEXT NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    char_start           INTEGER NOT NULL CHECK (char_start >= 0),
    char_end             INTEGER NOT NULL CHECK (char_end > char_start),
    source_citation      TEXT NOT NULL,
    is_synthetic         BOOLEAN NOT NULL DEFAULT FALSE,
    embedding            vector(1536) NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (document_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_document_chunks_embedding_hnsw
    ON document_chunks USING hnsw (embedding vector_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_document_chunks_fts
    ON document_chunks USING gin (
        to_tsvector(
            'simple',
            COALESCE(document_name, '') || ' ' || COALESCE(policy_topic, '') || ' ' ||
            COALESCE(section, '') || ' ' || COALESCE(content, '')
        )
    );

CREATE INDEX IF NOT EXISTS idx_document_chunks_document_id
    ON document_chunks (document_id);

CREATE INDEX IF NOT EXISTS idx_document_chunks_topic_lower
    ON document_chunks (LOWER(policy_topic))
    WHERE policy_topic IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_document_chunks_doc_name_lower
    ON document_chunks (LOWER(document_name));

CREATE INDEX IF NOT EXISTS idx_document_chunks_is_synthetic
    ON document_chunks (is_synthetic);

CREATE INDEX IF NOT EXISTS idx_documents_file_sha256
    ON documents (file_sha256);

CREATE INDEX IF NOT EXISTS idx_documents_is_synthetic
    ON documents (is_synthetic);
