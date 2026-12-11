"""Compatibility migration for the PostgreSQL + pgvector document architecture.

This migration is intentionally additive and safe to run repeatedly. It
preserves existing documents and chunks, backfills ownership from the parent
document, and marks old vector indexes for repair rather than exposing
unverified embeddings through retrieval.

It is split into two phases because the new ``document_pages``,
``document_chunks`` (composite key), ``document_embeddings`` and
``index_manifests`` tables declare foreign keys to ``documents(id, user_id)``.
That unique key must exist *before* SQLAlchemy creates those tables on an
existing deployment.
"""

from __future__ import annotations

from sqlalchemy import text

from database.models import Base


_DOCUMENT_COLUMNS = [
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS indexing_version varchar(64)",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS indexing_fingerprint varchar(64)",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS indexing_status varchar(30) NOT NULL DEFAULT 'pending'",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding_model varchar(255)",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding_model_revision varchar(100)",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding_dimension integer",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS deletion_status varchar(30) NOT NULL DEFAULT 'active'",
]

_DOCUMENT_CONSTRAINTS = [
    "ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_ingestion_status_check",
    """ALTER TABLE documents ADD CONSTRAINT documents_ingestion_status_check
       CHECK (ingestion_status IN ('pending','processing','completed','failed','repair_required'))""",
    "ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_indexing_status_check",
    """ALTER TABLE documents ADD CONSTRAINT documents_indexing_status_check
       CHECK (indexing_status IN ('pending','indexing','indexed','failed','repair_required'))""",
    "ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_deletion_status_check",
    """ALTER TABLE documents ADD CONSTRAINT documents_deletion_status_check
       CHECK (deletion_status IN ('active','deletion_pending','cleanup_in_progress','deleted','cleanup_failed'))""",
    """DO $$ BEGIN
       ALTER TABLE documents ADD CONSTRAINT uq_documents_id_user UNIQUE (id, user_id);
       EXCEPTION WHEN duplicate_object OR duplicate_table THEN NULL; END $$""",
]

_CHUNK_COLUMNS = [
    "ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS user_id uuid",
    "ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS chunk_text text",
    "ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS indexing_version varchar(64)",
]

_CHUNK_BACKFILL = [
    # Chunks without a parent document cannot be attributed or retried safely.
    """DELETE FROM document_chunks c
       WHERE NOT EXISTS (SELECT 1 FROM documents d WHERE d.id = c.document_id)""",
    """UPDATE document_chunks c
       SET user_id = d.user_id,
           indexing_version = COALESCE(c.indexing_version, 'v1'),
           chunk_text = COALESCE(c.chunk_text, ''),
           content_hash = COALESCE(
               c.content_hash,
               encode(digest(c.chunk_id::text, 'sha256'), 'hex')
           )
       FROM documents d
       WHERE c.document_id = d.id""",
    "ALTER TABLE document_chunks ALTER COLUMN user_id SET NOT NULL",
    "ALTER TABLE document_chunks ALTER COLUMN indexing_version SET DEFAULT 'v1'",
    "ALTER TABLE document_chunks ALTER COLUMN indexing_version SET NOT NULL",
    "ALTER TABLE document_chunks ALTER COLUMN chunk_text SET DEFAULT ''",
    "ALTER TABLE document_chunks ALTER COLUMN chunk_text SET NOT NULL",
    # Re-key legacy content-addressed IDs with the deterministic v2 identity.
    """UPDATE document_chunks
       SET chunk_id = encode(
           digest(
             user_id::text || '|' || document_id::text || '|' ||
             indexing_version || '|' || chunk_index::text || '|' ||
             content_hash || '|deterministic-chunk-v2',
             'sha256'
           ),
           'hex'
       )""",
]

_CHUNK_CONSTRAINTS = [
    "ALTER TABLE document_chunks DROP CONSTRAINT IF EXISTS uq_chunks_document_chunk_index",
    # Legacy deployments created an implicit (document_id, chunk_index) key
    # that would forbid multiple indexed versions of the same chunk position.
    "ALTER TABLE document_chunks DROP CONSTRAINT IF EXISTS document_chunks_document_id_chunk_index_key",
    """DO $$ BEGIN
       ALTER TABLE document_chunks
       ADD CONSTRAINT uq_chunks_chunk_id UNIQUE (chunk_id);
       EXCEPTION WHEN duplicate_object OR duplicate_table THEN NULL; END $$""",
    """DO $$ BEGIN
       ALTER TABLE document_chunks
       ADD CONSTRAINT uq_chunks_id_document_user
       UNIQUE (chunk_id, document_id, user_id);
       EXCEPTION WHEN duplicate_object OR duplicate_table THEN NULL; END $$""",
    """DO $$ BEGIN
       ALTER TABLE document_chunks
       ADD CONSTRAINT uq_chunks_document_version_index
       UNIQUE (document_id, indexing_version, chunk_index);
       EXCEPTION WHEN duplicate_object OR duplicate_table THEN NULL; END $$""",
    """DO $$ BEGIN
       ALTER TABLE document_chunks
       ADD CONSTRAINT fk_document_chunks_document_user
       FOREIGN KEY (document_id, user_id)
       REFERENCES documents(id, user_id) ON DELETE CASCADE;
       EXCEPTION WHEN duplicate_object OR duplicate_table THEN NULL; END $$""",
]

_MARK_LEGACY_INDEXES = [
    # Existing Chroma/BM25 data was not yet verified in PostgreSQL. Keep the
    # documents visible in listings but exclude them from retrieval until an
    # explicit repair/rebuild writes and verifies pgvector records.
    """UPDATE documents
       SET indexing_status = 'repair_required',
           ingestion_status = CASE
               WHEN ingestion_status = 'completed' THEN 'completed'
               ELSE ingestion_status
           END
       WHERE indexing_version IS NULL
         AND deleted_at IS NULL""",
]


def _table_exists(connection, name: str) -> bool:
    from sqlalchemy import inspect

    return inspect(connection).has_table(name)


def prepare_document_architecture_v2(connection) -> None:
    """Add columns/keys needed before dependent tables are created."""
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

    if _table_exists(connection, "documents"):
        for statement in _DOCUMENT_COLUMNS:
            connection.execute(text(statement))
        for statement in _DOCUMENT_CONSTRAINTS:
            connection.execute(text(statement))

    if _table_exists(connection, "document_chunks"):
        for statement in _CHUNK_COLUMNS:
            connection.execute(text(statement))
        for statement in _CHUNK_BACKFILL:
            connection.execute(text(statement))
        for statement in _CHUNK_CONSTRAINTS:
            connection.execute(text(statement))


def finalize_document_architecture_v2(connection) -> None:
    """Create new tables/indexes and quarantine unverified legacy indexes."""
    Base.metadata.create_all(connection)

    # create_all skips indexes on pre-existing tables; create them explicitly.
    for table in Base.metadata.tables.values():
        for index in table.indexes:
            index.create(connection, checkfirst=True)

    for statement in _MARK_LEGACY_INDEXES:
        connection.execute(text(statement))


def apply_document_architecture_v2(connection) -> None:
    """Run both migration phases (used by Alembic and one-off scripts)."""
    prepare_document_architecture_v2(connection)
    finalize_document_architecture_v2(connection)
