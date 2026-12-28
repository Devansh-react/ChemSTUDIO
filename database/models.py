from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    desc,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB, UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from Config.settings import get_settings


# The dimension is configured from the embedding model (BAAI/bge-small-en-v1.5
# produces 384-dimensional vectors). It is kept in one place so migrations,
# ingestion and retrieval cannot disagree silently.
EMBEDDING_DIMENSION = get_settings().embedding_dimension


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    hashed_password: Mapped[Optional[str]] = mapped_column(String(255))
    full_name: Mapped[Optional[str]] = mapped_column(String(255))
    organization: Mapped[Optional[str]] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(
        String(50), nullable=False, default="user"
    )
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    api_keys: Mapped[list["ApiKey"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    documents: Mapped[list["Document"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    workflow_runs: Mapped[list["WorkflowRun"]] = relationship(back_populates="user")
    reviews: Mapped[list["HumanReview"]] = relationship(back_populates="reviewer")
    audit_logs: Mapped[list["AuditLog"]] = relationship(back_populates="user")

    __table_args__ = (
        CheckConstraint("role IN ('user','admin','service')", name="users_role_check"),
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    expires_at: Mapped[Optional[datetime]]
    last_used_at: Mapped[Optional[datetime]]
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    revoked_at: Mapped[Optional[datetime]]

    user: Mapped["User"] = relationship(back_populates="api_keys")

    __table_args__ = (
        Index("ix_api_keys_user_id", "user_id"),
        Index("ix_api_keys_key_prefix", "key_prefix"),
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    # Server-controlled relative path below the upload root. Never accept this
    # value from a client.
    object_key: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime_type: Mapped[Optional[str]] = mapped_column(String(100))
    total_pages: Mapped[Optional[int]]
    chunk_count: Mapped[int] = mapped_column(nullable=False, default=0)
    ingestion_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending"
    )
    ingestion_error: Mapped[Optional[str]] = mapped_column(Text)
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)

    # PostgreSQL/pgvector indexing state. The Chroma columns remain only as
    # deprecated migration artifacts until the rollback window has closed.
    indexing_version: Mapped[Optional[str]] = mapped_column(String(64))
    indexing_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    indexing_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending"
    )
    embedding_model: Mapped[Optional[str]] = mapped_column(String(255))
    embedding_model_revision: Mapped[Optional[str]] = mapped_column(String(100))
    embedding_dimension: Mapped[Optional[int]]
    chroma_collection: Mapped[Optional[str]] = mapped_column(String(255))
    bm25_indexed: Mapped[bool] = mapped_column(nullable=False, default=False)

    deletion_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="active"
    )
    document_metadata: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    deleted_at: Mapped[Optional[datetime]]

    user: Mapped["User"] = relationship(back_populates="documents")
    chunks: Mapped[list["DocumentChunk"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )
    pages: Mapped[list["DocumentPage"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )
    manifests: Mapped[list["IndexManifest"]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )
    run_documents: Mapped[list["WorkflowRunDocument"]] = relationship(back_populates="document")

    __table_args__ = (
        CheckConstraint(
            "ingestion_status IN ('pending','processing','completed','failed','repair_required')",
            name="documents_ingestion_status_check",
        ),
        CheckConstraint(
            "indexing_status IN ('pending','indexing','indexed','failed','repair_required')",
            name="documents_indexing_status_check",
        ),
        CheckConstraint(
            "deletion_status IN ('active','deletion_pending','cleanup_in_progress','deleted','cleanup_failed')",
            name="documents_deletion_status_check",
        ),
        CheckConstraint("file_size_bytes >= 0", name="documents_file_size_check"),
        CheckConstraint("total_pages >= 0", name="documents_total_pages_check"),
        CheckConstraint("chunk_count >= 0", name="documents_chunk_count_check"),
        UniqueConstraint("id", "user_id", name="uq_documents_id_user"),
        Index("idx_documents_user", "user_id", postgresql_where=text("deleted_at IS NULL")),
        Index("idx_documents_checksum", "checksum_sha256"),
        Index("idx_documents_indexing_version", "user_id", "indexing_version"),
        Index(
            "uq_documents_user_checksum_active",
            "user_id",
            "checksum_sha256",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class DocumentPage(Base):
    """Extracted page text retained for re-chunking without PDF re-extraction."""

    __tablename__ = "document_pages"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    page_number: Mapped[int] = mapped_column(nullable=False)
    page_text: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    document: Mapped["Document"] = relationship(back_populates="pages")

    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "user_id"],
            ["documents.id", "documents.user_id"],
            ondelete="CASCADE",
            name="fk_document_pages_document_user",
        ),
        UniqueConstraint(
            "document_id", "page_number", name="uq_document_pages_document_page"
        ),
        CheckConstraint("page_number > 0", name="document_pages_page_number_check"),
        Index("idx_document_pages_user", "user_id"),
        Index("idx_document_pages_document", "document_id"),
    )


class DocumentChunk(Base):
    __tablename__ = "document_chunks"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    # Deterministic identity: sha256(user_id|document_id|version|index|hash).
    # The same PDF owned by two users therefore produces different chunk IDs.
    chunk_id: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    page_number: Mapped[int] = mapped_column(nullable=False)
    chunk_index: Mapped[int] = mapped_column(nullable=False)
    section_heading: Mapped[Optional[str]] = mapped_column(String(512))
    char_start: Mapped[Optional[int]]
    char_end: Mapped[Optional[int]]
    token_count: Mapped[Optional[int]]
    content_hash: Mapped[Optional[str]] = mapped_column(String(64))
    indexing_version: Mapped[str] = mapped_column(String(64), nullable=False, default="v1")
    chroma_indexed: Mapped[bool] = mapped_column(nullable=False, default=False)
    bm25_indexed: Mapped[bool] = mapped_column(nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    document: Mapped["Document"] = relationship(back_populates="chunks")
    embeddings: Mapped[list["DocumentEmbedding"]] = relationship(
        back_populates="chunk",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "user_id"],
            ["documents.id", "documents.user_id"],
            ondelete="CASCADE",
            name="fk_document_chunks_document_user",
        ),
        UniqueConstraint("chunk_id", name="uq_chunks_chunk_id"),
        UniqueConstraint(
            "chunk_id",
            "document_id",
            "user_id",
            name="uq_chunks_id_document_user",
        ),
        UniqueConstraint(
            "document_id",
            "indexing_version",
            "chunk_index",
            name="uq_chunks_document_version_index",
        ),
        CheckConstraint("page_number > 0", name="chunks_page_number_check"),
        CheckConstraint("chunk_index >= 0", name="chunks_chunk_index_check"),
        CheckConstraint("char_start >= 0", name="chunks_char_start_check"),
        CheckConstraint("char_end >= char_start", name="chunks_char_end_check"),
        CheckConstraint("token_count >= 0", name="chunks_token_count_check"),
        Index("idx_chunks_document", "document_id"),
        Index("idx_chunks_user", "user_id"),
        Index("idx_chunks_indexing_version", "user_id", "indexing_version"),
    )


class DocumentEmbedding(Base):
    __tablename__ = "document_embeddings"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    chunk_id: Mapped[str] = mapped_column(String(128), nullable=False)
    document_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(
        Vector(EMBEDDING_DIMENSION), nullable=False
    )
    embedding_model: Mapped[str] = mapped_column(String(255), nullable=False)
    embedding_model_revision: Mapped[str] = mapped_column(String(100), nullable=False)
    indexing_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    chunk: Mapped["DocumentChunk"] = relationship(back_populates="embeddings")

    __table_args__ = (
        ForeignKeyConstraint(
            ["chunk_id", "document_id", "user_id"],
            [
                "document_chunks.chunk_id",
                "document_chunks.document_id",
                "document_chunks.user_id",
            ],
            ondelete="CASCADE",
            name="fk_embeddings_chunk_owner",
        ),
        UniqueConstraint("chunk_id", name="uq_embeddings_chunk_id"),
        CheckConstraint(
            "embedding_model <> ''", name="embeddings_model_not_empty_check"
        ),
        Index("idx_embeddings_user", "user_id"),
        Index("idx_embeddings_document", "document_id"),
        Index(
            "idx_embeddings_user_document_version",
            "user_id",
            "document_id",
            "indexing_version",
        ),
        Index(
            "ix_document_embeddings_vector_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


class IndexManifest(Base):
    __tablename__ = "index_manifests"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    document_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    indexing_version: Mapped[str] = mapped_column(String(64), nullable=False)
    indexing_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_chunk_count: Mapped[int] = mapped_column(nullable=False, default=0)
    embedding_model: Mapped[str] = mapped_column(String(255), nullable=False)
    embedding_model_revision: Mapped[str] = mapped_column(String(100), nullable=False)
    embedding_dimension: Mapped[int] = mapped_column(nullable=False)
    configuration: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    last_verified_at: Mapped[Optional[datetime]]
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    document: Mapped["Document"] = relationship(back_populates="manifests")
    expected_chunks: Mapped[list["IndexManifestChunk"]] = relationship(
        back_populates="manifest",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id", "user_id"],
            ["documents.id", "documents.user_id"],
            ondelete="CASCADE",
            name="fk_index_manifests_document_user",
        ),
        UniqueConstraint(
            "document_id", "indexing_version", name="uq_manifest_document_version"
        ),
        CheckConstraint(
            "status IN ('pending','indexing','complete','failed','repair_required','superseded')",
            name="index_manifests_status_check",
        ),
        CheckConstraint(
            "expected_chunk_count >= 0", name="index_manifests_expected_chunks_check"
        ),
        CheckConstraint(
            "embedding_dimension > 0", name="index_manifests_dimension_check"
        ),
        Index("idx_manifests_user_document", "user_id", "document_id"),
        Index("idx_manifests_status", "status"),
    )


class IndexManifestChunk(Base):
    __tablename__ = "index_manifest_chunks"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    manifest_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("index_manifests.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    document_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    chunk_id: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_index: Mapped[int] = mapped_column(nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    page_number: Mapped[int] = mapped_column(nullable=False)
    token_count: Mapped[int] = mapped_column(nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    manifest: Mapped["IndexManifest"] = relationship(back_populates="expected_chunks")

    __table_args__ = (
        UniqueConstraint(
            "manifest_id", "chunk_index", name="uq_manifest_chunks_index"
        ),
        UniqueConstraint("manifest_id", "chunk_id", name="uq_manifest_chunks_chunk"),
        Index("idx_manifest_chunks_manifest", "manifest_id"),
        Index("idx_manifest_chunks_user", "user_id"),
        Index("idx_manifest_chunks_document", "document_id"),
    )


class CleanupJob(Base):
    __tablename__ = "cleanup_jobs"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    document_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="document")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(nullable=False, default=10)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    scheduled_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    next_attempt_at: Mapped[Optional[datetime]]
    completed_at: Mapped[Optional[datetime]]
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint("kind IN ('document','user')", name="cleanup_jobs_kind_check"),
        CheckConstraint(
            "status IN ('pending','in_progress','completed','failed')",
            name="cleanup_jobs_status_check",
        ),
        CheckConstraint("attempts >= 0", name="cleanup_jobs_attempts_check"),
        CheckConstraint("max_attempts > 0", name="cleanup_jobs_max_attempts_check"),
        Index("idx_cleanup_jobs_status", "status", "next_attempt_at"),
        Index("idx_cleanup_jobs_user", "user_id"),
        Index("idx_cleanup_jobs_document", "document_id"),
    )


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    session_id: Mapped[Optional[str]] = mapped_column(String(64))
    task_type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="initialized")
    current_agent: Mapped[Optional[str]] = mapped_column(String(50))
    current_step: Mapped[Optional[int]]
    smiles: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_smiles: Mapped[Optional[str]] = mapped_column(Text)
    conditions: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    mechanism: Mapped[Optional[str]] = mapped_column(String(255))
    user_query: Mapped[Optional[str]] = mapped_column(Text)
    state_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    started_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    completed_at: Mapped[Optional[datetime]]
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    user: Mapped[Optional["User"]] = relationship(back_populates="workflow_runs")
    run_documents: Mapped[list["WorkflowRunDocument"]] = relationship(back_populates="workflow_run", cascade="all, delete-orphan")
    steps: Mapped[list["WorkflowStep"]] = relationship(back_populates="workflow_run", cascade="all, delete-orphan")
    predictions: Mapped[list["Prediction"]] = relationship(back_populates="workflow_run", cascade="all, delete-orphan")
    reviews: Mapped[list["HumanReview"]] = relationship(back_populates="workflow_run", cascade="all, delete-orphan")
    audit_logs: Mapped[list["AuditLog"]] = relationship(back_populates="workflow_run")

    __table_args__ = (
        CheckConstraint("task_type IN ('prediction','validation','explanation')", name="runs_task_type_check"),
        CheckConstraint("status IN ('initialized','running','human_review','completed','failed','cancelled')", name="runs_status_check"),
        Index("idx_runs_user_history", "user_id", desc("created_at")),
        Index("idx_runs_session", "session_id"),
    )


class WorkflowRunDocument(Base):
    __tablename__ = "workflow_run_documents"

    workflow_run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("documents.id", ondelete="RESTRICT"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="selected")
    retrieval_score: Mapped[Optional[float]]

    workflow_run: Mapped["WorkflowRun"] = relationship(back_populates="run_documents")
    document: Mapped["Document"] = relationship(back_populates="run_documents")

    __table_args__ = (
        CheckConstraint("role IN ('selected','retrieved','citation')", name="run_docs_role_check"),
    )


class WorkflowStep(Base):
    __tablename__ = "workflow_steps"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    workflow_run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    step_number: Mapped[int] = mapped_column(nullable=False)
    attempt_no: Mapped[int] = mapped_column(nullable=False, default=1)
    agent_name: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    input_state: Mapped[Optional[dict]] = mapped_column(JSONB)
    output_state: Mapped[Optional[dict]] = mapped_column(JSONB)
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    middleware_results: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    started_at: Mapped[Optional[datetime]]
    completed_at: Mapped[Optional[datetime]]
    duration_ms: Mapped[Optional[int]]

    workflow_run: Mapped["WorkflowRun"] = relationship(back_populates="steps")

    __table_args__ = (
        CheckConstraint("step_number >= 0", name="steps_step_number_check"),
        CheckConstraint("attempt_no > 0", name="steps_attempt_no_check"),
        CheckConstraint("status IN ('pending','running','completed','failed','skipped')", name="steps_status_check"),
        CheckConstraint("duration_ms >= 0", name="steps_duration_check"),
        UniqueConstraint("workflow_run_id", "step_number", "attempt_no", name="uq_steps_run_step_attempt"),
        Index("idx_steps_run", "workflow_run_id", "step_number"),
    )


class Prediction(Base):
    __tablename__ = "predictions"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    workflow_run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    attempt_no: Mapped[int] = mapped_column(nullable=False, default=1)
    prediction: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[Optional[float]]
    prediction_mechanism: Mapped[Optional[str]] = mapped_column(Text)
    prediction_metadata: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    validation_results: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    validation_score: Mapped[Optional[float]]
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    model_name: Mapped[Optional[str]] = mapped_column(String(255))
    model_version: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    completed_at: Mapped[Optional[datetime]]

    workflow_run: Mapped["WorkflowRun"] = relationship(back_populates="predictions")
    reviews: Mapped[list["HumanReview"]] = relationship(back_populates="prediction")

    __table_args__ = (
        CheckConstraint("attempt_no > 0", name="predictions_attempt_no_check"),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="predictions_confidence_check"),
        CheckConstraint("validation_score BETWEEN 0 AND 1", name="predictions_validation_score_check"),
        UniqueConstraint("workflow_run_id", "attempt_no", name="uq_predictions_run_attempt"),
        Index("idx_predictions_run", "workflow_run_id", desc("created_at")),
    )


class HumanReview(Base):
    __tablename__ = "human_reviews"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    workflow_run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    prediction_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("predictions.id", ondelete="SET NULL")
    )
    reviewer_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    mode: Mapped[str] = mapped_column(String(30), nullable=False)
    decision: Mapped[str] = mapped_column(String(20), nullable=False)
    comment: Mapped[Optional[str]] = mapped_column(Text)
    edited_fields: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    payload_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)
    resolved_at: Mapped[Optional[datetime]]

    workflow_run: Mapped["WorkflowRun"] = relationship(back_populates="reviews")
    prediction: Mapped[Optional["Prediction"]] = relationship(back_populates="reviews")
    reviewer: Mapped[Optional["User"]] = relationship(back_populates="reviews")

    __table_args__ = (
        CheckConstraint("mode IN ('pre_prediction','post_prediction')", name="reviews_mode_check"),
        CheckConstraint("decision IN ('approve','reject','retry','modify')", name="reviews_decision_check"),
        Index("idx_reviews_run", "workflow_run_id", desc("created_at")),
    )


class IdempotencyRecord(Base):
    """Durable 24-hour idempotency record for write API requests.

    The unique constraint on ``(user_id, endpoint, idempotency_key)`` is the
    cross-worker coordination point. Rows never store raw credentials or API
    keys: only a hash of the canonical request payload and the completed
    response status/body are retained for replay.
    """

    __tablename__ = "idempotency_records"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    endpoint: Mapped[str] = mapped_column(String(100), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="processing"
    )
    response_status_code: Mapped[Optional[int]]
    response_body: Mapped[Optional[dict]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        nullable=False, default=datetime.utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        nullable=False, default=datetime.utcnow
    )
    expires_at: Mapped[datetime] = mapped_column(nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "endpoint",
            "idempotency_key",
            name="uq_idempotency_user_endpoint_key",
        ),
        CheckConstraint(
            "status IN ('processing','completed')",
            name="idempotency_records_status_check",
        ),
        CheckConstraint(
            "response_status_code IS NULL OR "
            "(response_status_code >= 100 AND response_status_code < 600)",
            name="idempotency_records_response_status_check",
        ),
        Index("idx_idempotency_expires_at", "expires_at"),
        Index("idx_idempotency_user_endpoint", "user_id", "endpoint"),
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    workflow_run_id: Mapped[Optional[UUID]] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_runs.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_type: Mapped[Optional[str]] = mapped_column(String(50))
    resource_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True))
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    ip_address: Mapped[Optional[str]] = mapped_column(INET)
    user_agent: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    user: Mapped[Optional["User"]] = relationship(back_populates="audit_logs")
    workflow_run: Mapped[Optional["WorkflowRun"]] = relationship(back_populates="audit_logs")

    __table_args__ = (
        Index("idx_audit_user_time", "user_id", desc("created_at")),
    )