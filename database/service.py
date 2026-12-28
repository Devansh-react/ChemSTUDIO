from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID
from typing import Any, Optional, List
from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    User, ApiKey, Document, DocumentChunk,
    WorkflowRun, WorkflowStep, Prediction, HumanReview, WorkflowRunDocument,
    CleanupJob, AuditLog, IdempotencyRecord,
)
from database.database import Database


IDEMPOTENCY_RETENTION_HOURS = 24


@dataclass(frozen=True)
class IdempotencyAcquisition:
    """Outcome of an atomic idempotency-key acquisition attempt."""

    state: str  # acquired | replay | mismatch | in_progress
    record: Optional[IdempotencyRecord] = None


class DatabaseService:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _document_preference():
        """Order live document rows by usefulness, then recency."""
        return (
            case((Document.ingestion_status == "completed", 0), else_=1),
            Document.chunk_count.desc(),
            Document.created_at.desc(),
        )

    # ============ USERS ============
    async def create_user(self, email: str, hashed_password: str, full_name: str = None,
                          organization: str = None, role: str = "user") -> User:
        async with self.db.session() as session:
            user = User(
                email=email,
                hashed_password=hashed_password,
                full_name=full_name,
                organization=organization,
                role=role
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user

    async def get_user_by_email(self, email: str) -> Optional[User]:
        async with self.db.session() as session:
            result = await session.execute(select(User).where(User.email == email))
            return result.scalar_one_or_none()

    async def get_user_by_id(self, user_id: UUID) -> Optional[User]:
        async with self.db.session() as session:
            result = await session.execute(select(User).where(User.id == user_id))
            return result.scalar_one_or_none()

    async def update_user_password_hash(self, user_id: UUID, hashed_password: str) -> None:
        """Persist a new password hash after a successful legacy login."""
        async with self.db.session() as session:
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(hashed_password=hashed_password, updated_at=datetime.utcnow())
            )
            await session.commit()

    # ============ API KEYS ============
    async def create_api_key(self, user_id: UUID, key_prefix: str, key_hash: str,
                             name: str, scopes: List[str] = None, expires_at: datetime = None) -> ApiKey:
        async with self.db.session() as session:
            api_key = ApiKey(
                user_id=user_id,
                key_prefix=key_prefix,
                key_hash=key_hash,
                name=name,
                # Preserve an explicit empty scope list. Only an omitted
                # (None) value defaults to the least-privilege predict scope;
                # empty scopes must never inherit elevated access.
                scopes=list(scopes) if scopes is not None else ["predict"],
                expires_at=expires_at
            )
            session.add(api_key)
            await session.commit()
            await session.refresh(api_key)
            return api_key

    async def get_api_key_by_hash(self, key_hash: str) -> Optional[ApiKey]:
        async with self.db.session() as session:
            result = await session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
            return result.scalar_one_or_none()

    async def update_api_key_last_used(self, api_key_id: UUID) -> None:
        """Update last_used_at timestamp for an API key."""
        from datetime import datetime, timezone
        async with self.db.session() as session:
            await session.execute(
                update(ApiKey)
                .where(ApiKey.id == api_key_id)
                .values(last_used_at=datetime.now(timezone.utc))
            )
            await session.commit()

    # ============ DOCUMENTS ============
    async def create_document(self, user_id: UUID, filename: str, object_key: str,
                              file_size_bytes: int, checksum_sha256: str,
                              mime_type: str = None, total_pages: int = None) -> Document:
        async with self.db.session() as session:
            doc = Document(
                user_id=user_id,
                filename=filename,
                object_key=object_key,
                file_size_bytes=file_size_bytes,
                checksum_sha256=checksum_sha256,
                mime_type=mime_type,
                total_pages=total_pages,
                ingestion_status="pending"
            )
            session.add(doc)
            try:
                await session.commit()
            except IntegrityError as error:
                await session.rollback()
                constraint = getattr(
                    getattr(error.orig, "diag", None),
                    "constraint_name",
                    None,
                )
                if constraint != "uq_documents_user_checksum_active":
                    raise
                # Another upload won the race for the same content. Reuse the
                # existing live row instead of returning a duplicate error.
                result = await session.execute(
                    select(Document)
                    .where(Document.user_id == user_id)
                    .where(Document.checksum_sha256 == checksum_sha256)
                    .where(Document.deleted_at.is_(None))
                    .order_by(*self._document_preference())
                    .limit(1)
                )
                existing = result.scalar_one_or_none()
                if existing is None:
                    raise
                return existing
            await session.refresh(doc)
            return doc

    async def update_document_ingestion(
        self,
        doc_id: UUID,
        status: str,
        chunk_count: int = None,
        chroma_collection: str = None,
        error: str = None,
        bm25_indexed: bool = False,
        *,
        user_id: UUID | None = None,
        indexing_status: str | None = None,
        indexing_version: str | None = None,
        indexing_fingerprint: str | None = None,
        embedding_model: str | None = None,
        embedding_model_revision: str | None = None,
        embedding_dimension: int | None = None,
        total_pages: int | None = None,
    ) -> Document:
        async with self.db.session() as session:
            values = {"ingestion_status": status, "updated_at": datetime.utcnow()}
            if chunk_count is not None:
                values["chunk_count"] = chunk_count
            if chroma_collection:
                # Deprecated rollback artifact; never required by pgvector.
                values["chroma_collection"] = chroma_collection
            if error is not None:
                values["ingestion_error"] = error
            if bm25_indexed:
                values["bm25_indexed"] = True
            if indexing_status is not None:
                values["indexing_status"] = indexing_status
            if indexing_version is not None:
                values["indexing_version"] = indexing_version
            if indexing_fingerprint is not None:
                values["indexing_fingerprint"] = indexing_fingerprint
            if embedding_model is not None:
                values["embedding_model"] = embedding_model
            if embedding_model_revision is not None:
                values["embedding_model_revision"] = embedding_model_revision
            if embedding_dimension is not None:
                values["embedding_dimension"] = embedding_dimension
            if total_pages is not None:
                values["total_pages"] = total_pages

            statement = update(Document).where(Document.id == doc_id)
            if user_id is not None:
                statement = statement.where(Document.user_id == user_id)
            await session.execute(statement.values(**values))
            await session.commit()

            document = await self.get_document(doc_id)
            if document is None:
                raise LookupError(f"Document {doc_id} not found")
            return document

    async def update_document_storage(
        self,
        doc_id: UUID,
        user_id: UUID,
        object_key: str,
        file_size_bytes: int,
    ) -> None:
        async with self.db.session() as session:
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .where(Document.user_id == user_id)
                .values(
                    object_key=object_key,
                    file_size_bytes=file_size_bytes,
                    updated_at=datetime.utcnow(),
                )
            )
            await session.commit()

    async def list_user_documents(
        self,
        user_id: UUID,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        ingestion_status: str | None = None,
        include_deleted: bool = False,
    ) -> tuple[List[Document], int]:
        """Return paginated documents owned by one user."""
        async with self.db.session() as session:
            filters = [Document.user_id == user_id]
            if not include_deleted:
                filters.append(Document.deleted_at.is_(None))
            if status:
                filters.append(Document.deletion_status == status)
            if ingestion_status:
                filters.append(Document.ingestion_status == ingestion_status)
            total = await session.scalar(
                select(func.count()).select_from(Document).where(*filters)
            )
            result = await session.execute(
                select(Document)
                .where(*filters)
                .order_by(Document.created_at.desc())
                .limit(max(1, min(limit, 200)))
                .offset(max(0, offset))
            )
            return list(result.scalars().all()), int(total or 0)

    async def get_user_document_any_status(
        self, doc_id: UUID, user_id: UUID
    ) -> Optional[Document]:
        async with self.db.session() as session:
            result = await session.execute(
                select(Document)
                .where(Document.id == doc_id)
                .where(Document.user_id == user_id)
            )
            return result.scalar_one_or_none()

    async def get_user_storage_usage(self, user_id: UUID) -> dict[str, int]:
        async with self.db.session() as session:
            result = await session.execute(
                select(
                    func.count(Document.id),
                    func.coalesce(func.sum(Document.file_size_bytes), 0),
                ).where(Document.user_id == user_id)
                .where(Document.deleted_at.is_(None))
            )
            count, total_bytes = result.one()
            return {"document_count": int(count or 0), "total_bytes": int(total_bytes or 0)}

    async def mark_document_deletion_pending(
        self, doc_id: UUID, user_id: UUID
    ) -> Optional[Document]:
        async with self.db.session() as session:
            result = await session.execute(
                select(Document)
                .where(Document.id == doc_id)
                .where(Document.user_id == user_id)
                .where(Document.deleted_at.is_(None))
                .with_for_update()
            )
            document = result.scalar_one_or_none()
            if document is None:
                return None
            if document.deletion_status == "active":
                document.deletion_status = "deletion_pending"
                document.deleted_at = datetime.utcnow()
                document.updated_at = datetime.utcnow()
                await session.commit()
            await session.refresh(document)
            return document

    async def set_deletion_status(
        self, doc_id: UUID, user_id: UUID, status: str
    ) -> None:
        async with self.db.session() as session:
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .where(Document.user_id == user_id)
                .values(deletion_status=status, updated_at=datetime.utcnow())
            )
            await session.commit()

    # ============ CLEANUP JOBS ============
    async def create_cleanup_job(
        self,
        *,
        user_id: UUID,
        document_id: UUID | None,
        kind: str = "document",
        max_attempts: int = 10,
    ) -> CleanupJob:
        async with self.db.session() as session:
            existing = await session.execute(
                select(CleanupJob)
                .where(CleanupJob.user_id == user_id)
                .where(CleanupJob.kind == kind)
                .where(
                    CleanupJob.document_id.is_(document_id)
                    if document_id is None
                    else CleanupJob.document_id == document_id
                )
                .where(CleanupJob.status.in_(["pending", "in_progress", "failed"]))
                .order_by(CleanupJob.created_at.desc())
                .limit(1)
            )
            job = existing.scalar_one_or_none()
            if job is not None:
                return job

            job = CleanupJob(
                user_id=user_id,
                document_id=document_id,
                kind=kind,
                status="pending",
                max_attempts=max_attempts,
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            return job

    async def get_cleanup_job(self, job_id: UUID) -> Optional[CleanupJob]:
        async with self.db.session() as session:
            result = await session.execute(
                select(CleanupJob).where(CleanupJob.id == job_id)
            )
            return result.scalar_one_or_none()

    async def list_due_cleanup_jobs(self, limit: int = 20) -> List[CleanupJob]:
        async with self.db.session() as session:
            result = await session.execute(
                select(CleanupJob)
                .where(
                    (
                        (CleanupJob.status == "pending")
                        & (
                            CleanupJob.next_attempt_at.is_(None)
                            | (CleanupJob.next_attempt_at <= datetime.utcnow())
                        )
                    )
                    | (
                        (CleanupJob.status == "failed")
                        & CleanupJob.next_attempt_at.is_not(None)
                        & (CleanupJob.next_attempt_at <= datetime.utcnow())
                    )
                )
                .order_by(CleanupJob.created_at)
                .limit(limit)
            )
            return list(result.scalars().all())

    async def claim_cleanup_job(
        self,
        job_id: UUID,
        *,
        lease_seconds: int = 300,
        force: bool = False,
    ) -> Optional[CleanupJob]:
        """Atomically claim one due job; return None when it is not claimable.

        ``updated_at`` acts as the lease timestamp. A crash leaves the row
        ``in_progress`` until the lease expires, at which point another worker
        can reclaim it. ``force`` is used by manual/background-task processing
        to run a retry immediately; scheduled workers leave it false and honor
        ``next_attempt_at``.
        """
        async with self.db.session() as session:
            result = await session.execute(
                text(
                    """
                    UPDATE cleanup_jobs
                    SET status = 'in_progress',
                        attempts = attempts + 1,
                        updated_at = timezone('utc', now())
                    WHERE id = :job_id
                      AND (
                        (
                          status = 'pending'
                          AND attempts < max_attempts
                          AND (
                            :force
                            OR next_attempt_at IS NULL
                            OR next_attempt_at <= timezone('utc', now())
                          )
                        )
                        OR (
                          status = 'failed'
                          AND attempts < max_attempts
                          AND (
                            :force
                            OR (
                              next_attempt_at IS NOT NULL
                              AND next_attempt_at <= timezone('utc', now())
                            )
                          )
                        )
                        OR (
                          status = 'in_progress'
                          AND attempts < max_attempts
                          AND updated_at <=
                            timezone('utc', now())
                            - make_interval(secs => :lease_seconds)
                        )
                      )
                    RETURNING id
                    """
                ),
                {
                    "job_id": job_id,
                    "lease_seconds": int(lease_seconds),
                    "force": bool(force),
                },
            )
            claimed_id = result.scalar_one_or_none()
            if claimed_id is None:
                return None
            await session.commit()
            job = await session.get(CleanupJob, claimed_id)
            return job

    async def claim_due_cleanup_jobs(
        self, limit: int = 20, *, lease_seconds: int = 300
    ) -> List[CleanupJob]:
        """Claim a batch of due/stale jobs without double-processing."""
        if limit <= 0:
            return []
        async with self.db.session() as session:
            result = await session.execute(
                text(
                    """
                    WITH candidates AS (
                      SELECT id
                      FROM cleanup_jobs
                      WHERE (
                          status = 'pending'
                          AND (
                            next_attempt_at IS NULL
                            OR next_attempt_at <= timezone('utc', now())
                          )
                        )
                        OR (
                          status = 'failed'
                          AND next_attempt_at IS NOT NULL
                          AND next_attempt_at <= timezone('utc', now())
                        )
                        OR (
                          status = 'in_progress'
                          AND attempts < max_attempts
                          AND updated_at <=
                            timezone('utc', now())
                            - make_interval(secs => :lease_seconds)
                        )
                      ORDER BY created_at
                      FOR UPDATE SKIP LOCKED
                      LIMIT :limit
                    )
                    UPDATE cleanup_jobs job
                    SET status = 'in_progress',
                        attempts = attempts + 1,
                        updated_at = timezone('utc', now())
                    FROM candidates
                    WHERE job.id = candidates.id
                    RETURNING job.id
                    """
                ),
                {"limit": int(limit), "lease_seconds": int(lease_seconds)},
            )
            claimed_ids = [row[0] for row in result.all()]
            if not claimed_ids:
                return []
            await session.commit()
            jobs = await session.execute(
                select(CleanupJob)
                .where(CleanupJob.id.in_(claimed_ids))
                .order_by(CleanupJob.created_at)
            )
            return list(jobs.scalars().all())

    async def touch_cleanup_job(self, job_id: UUID) -> None:
        """Renew the in-progress lease while a long cleanup step is running.

        Lease timestamps use the database clock so renewal is monotonic even
        when an application host's clock drifts from PostgreSQL's.
        """
        async with self.db.session() as session:
            await session.execute(
                text(
                    """
                    UPDATE cleanup_jobs
                    SET updated_at = timezone('utc', now())
                    WHERE id = :job_id
                      AND status = 'in_progress'
                    """
                ),
                {"job_id": job_id},
            )
            await session.commit()

    async def reap_exhausted_cleanup_jobs(
        self, *, lease_seconds: int = 300
    ) -> int:
        """Fail stale jobs that used their whole retry budget while leased.

        A crash on the final attempt would otherwise leave a row ``in_progress``
        forever. Such a job must not run again, but it must become observable as
        failed rather than disappearing from every due-job query.
        """
        async with self.db.session() as session:
            result = await session.execute(
                text(
                    """
                    WITH reaped AS (
                      UPDATE cleanup_jobs
                      SET status = 'failed',
                          last_error = COALESCE(
                            last_error,
                            'Retry budget exhausted after worker lease.'
                          ),
                          updated_at = timezone('utc', now())
                      WHERE status = 'in_progress'
                        AND attempts >= max_attempts
                        AND updated_at <=
                          timezone('utc', now())
                          - make_interval(secs => :lease_seconds)
                      RETURNING document_id, user_id
                    ),
                    documents_failed AS (
                      UPDATE documents document
                      SET deletion_status = 'cleanup_failed',
                          updated_at = timezone('utc', now())
                      FROM reaped
                      WHERE reaped.document_id IS NOT NULL
                        AND document.id = reaped.document_id
                        AND document.user_id = reaped.user_id
                        AND document.deletion_status <> 'deleted'
                      RETURNING document.id
                    )
                    SELECT count(*) FROM reaped
                    """
                ),
                {"lease_seconds": int(lease_seconds)},
            )
            reaped_count = int(result.scalar_one() or 0)
            if reaped_count:
                await session.commit()
            return reaped_count

    async def update_cleanup_job(
        self,
        job_id: UUID,
        *,
        status: str,
        error: str | None = None,
        next_attempt_at: datetime | None = None,
        clear_next_attempt: bool = False,
        increment_attempts: bool = False,
    ) -> None:
        async with self.db.session() as session:
            values: dict = {
                "status": status,
                "updated_at": datetime.utcnow(),
            }
            if error is not None:
                values["last_error"] = error
            if clear_next_attempt:
                values["next_attempt_at"] = None
            elif next_attempt_at is not None:
                values["next_attempt_at"] = next_attempt_at
            if status == "completed":
                values["completed_at"] = datetime.utcnow()
            if increment_attempts:
                job = await session.get(CleanupJob, job_id)
                if job is not None:
                    values["attempts"] = job.attempts + 1
            await session.execute(
                update(CleanupJob).where(CleanupJob.id == job_id).values(**values)
            )
            await session.commit()

    async def list_user_documents_for_cleanup(self, user_id: UUID) -> List[Document]:
        async with self.db.session() as session:
            result = await session.execute(
                select(Document)
                .where(Document.user_id == user_id)
                .where(Document.deleted_at.is_(None))
                .order_by(Document.created_at)
            )
            return list(result.scalars().all())

    # ============ AUDIT ============
    async def add_audit_log(
        self,
        *,
        user_id: UUID | None,
        action: str,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        workflow_run_id: UUID | None = None,
        details: dict | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        async with self.db.session() as session:
            session.add(
                AuditLog(
                    user_id=user_id,
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    workflow_run_id=workflow_run_id,
                    details=details or {},
                    ip_address=ip_address,
                    user_agent=user_agent,
                )
            )
            await session.commit()

    async def get_document(self, doc_id: UUID) -> Optional[Document]:
        async with self.db.session() as session:
            result = await session.execute(select(Document).where(Document.id == doc_id))
            return result.scalar_one_or_none()

    async def get_document_for_user(
        self, doc_id: UUID, user_id: UUID
    ) -> Optional[Document]:
        """Return a live document only when it belongs to the given user."""
        async with self.db.session() as session:
            result = await session.execute(
                select(Document)
                .where(Document.id == doc_id)
                .where(Document.user_id == user_id)
                .where(Document.deleted_at.is_(None))
            )
            return result.scalar_one_or_none()

    async def get_user_documents(self, user_id: UUID) -> List[Document]:
        async with self.db.session() as session:
            result = await session.execute(
                select(Document).where(Document.user_id == user_id, Document.deleted_at.is_(None))
                .order_by(Document.created_at.desc())
            )
            return result.scalars().all()

    async def get_document_by_checksum(self, user_id: UUID, checksum_sha256: str) -> Optional[Document]:
        """Return the best live document with the same content checksum.

        Legacy duplicate rows may have a newer failed upload alongside an
        older completed one, so status and chunk count take precedence over
        creation time.
        """
        async with self.db.session() as session:
            result = await session.execute(
                select(Document)
                .where(Document.user_id == user_id)
                .where(Document.checksum_sha256 == checksum_sha256)
                .where(Document.deleted_at.is_(None))
                .order_by(*self._document_preference())
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def create_document_chunks(self, doc_id: UUID, chunks: List[dict]) -> List[DocumentChunk]:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        async with self.db.session() as session:
            values = [
                {
                    "document_id": doc_id,
                    "chunk_id": c["chunk_id"],
                    "page_number": c["page_number"],
                    "chunk_index": c["chunk_index"],
                    "section_heading": c.get("section_heading"),
                    "char_start": c.get("char_start"),
                    "char_end": c.get("char_end"),
                    "token_count": c.get("token_count"),
                    "content_hash": c.get("content_hash"),
                }
                for c in chunks
            ]

            if not values:
                return []

            # Chunk IDs are stable across re-ingestion, so a repeat upload must
            # not fail on the unique constraints.
            await session.execute(
                pg_insert(DocumentChunk)
                .values(values)
                .on_conflict_do_nothing()
            )
            await session.commit()

            chunk_ids = [value["chunk_id"] for value in values]
            result = await session.execute(
                select(DocumentChunk)
                .where(DocumentChunk.document_id == doc_id)
                .where(DocumentChunk.chunk_id.in_(chunk_ids))
            )
            return list(result.scalars().all())

    # ============ WORKFLOW RUNS ============
    async def create_workflow_run(self, user_id: UUID, task_type: str, smiles: str,
                                  session_id: str = None, canonical_smiles: str = None,
                                  conditions: dict = None, mechanism: str = None,
                                  user_query: str = None) -> WorkflowRun:
        async with self.db.session() as session:
            run = WorkflowRun(
                user_id=user_id,
                task_type=task_type,
                status="initialized",
                smiles=smiles,
                canonical_smiles=canonical_smiles,
                conditions=conditions or {},
                mechanism=mechanism,
                user_query=user_query,
                session_id=session_id
            )
            session.add(run)
            await session.commit()
            await session.refresh(run)
            return run

    async def update_workflow_run_status(self, run_id: UUID, status: str,
                                         current_agent: str = None,
                                         current_step: int = None) -> WorkflowRun:
        async with self.db.session() as session:
            values = {"status": status, "updated_at": datetime.utcnow()}
            if current_agent:
                values["current_agent"] = current_agent
            if current_step is not None:
                values["current_step"] = current_step
            if status == "completed":
                values["completed_at"] = datetime.utcnow()

            await session.execute(
                update(WorkflowRun).where(WorkflowRun.id == run_id).values(**values)
            )
            await session.commit()
            return await self.get_workflow_run(run_id)

    async def get_workflow_run(self, run_id: UUID) -> Optional[WorkflowRun]:
        async with self.db.session() as session:
            result = await session.execute(select(WorkflowRun).where(WorkflowRun.id == run_id))
            return result.scalar_one_or_none()

    async def create_workflow_step(self, run_id: UUID, step_number: int, agent_name: str,
                                   attempt_no: int = 1, status: str = "pending",
                                   input_state: dict = None, output_state: dict = None) -> WorkflowStep:
        async with self.db.session() as session:
            step = WorkflowStep(
                workflow_run_id=run_id,
                step_number=step_number,
                attempt_no=attempt_no,
                agent_name=agent_name,
                status=status,
                input_state=input_state,
                output_state=output_state
            )
            session.add(step)
            await session.commit()
            await session.refresh(step)
            return step

    async def complete_workflow_step(self, step_id: UUID, status: str,
                                     output_state: dict = None, error: str = None,
                                     duration_ms: int = None) -> WorkflowStep:
        async with self.db.session() as session:
            values = {"status": status, "completed_at": datetime.utcnow()}
            if output_state:
                values["output_state"] = output_state
            if error:
                values["error_message"] = error
            if duration_ms:
                values["duration_ms"] = duration_ms

            await session.execute(
                update(WorkflowStep).where(WorkflowStep.id == step_id).values(**values)
            )
            await session.commit()
            return await self.get_workflow_step(step_id)

    async def get_workflow_step(self, step_id: UUID) -> Optional[WorkflowStep]:
        async with self.db.session() as session:
            result = await session.execute(select(WorkflowStep).where(WorkflowStep.id == step_id))
            return result.scalar_one_or_none()

    # ============ PREDICTIONS ============
    async def create_prediction(self, run_id: UUID, attempt_no: int, prediction: str,
                                confidence: float = None, mechanism: str = None,
                                metadata: dict = None, validation_results: dict = None,
                                validation_score: float = None, model_name: str = None,
                                model_version: str = None, warnings: list = None) -> Prediction:
        async with self.db.session() as session:
            pred = Prediction(
                workflow_run_id=run_id,
                attempt_no=attempt_no,
                prediction=prediction,
                confidence=confidence,
                prediction_mechanism=mechanism,
                prediction_metadata=metadata or {},
                validation_results=validation_results or {},
                validation_score=validation_score,
                warnings=warnings or [],
                model_name=model_name,
                model_version=model_version
            )
            session.add(pred)
            await session.commit()
            await session.refresh(pred)
            return pred

    async def get_prediction(self, prediction_id: UUID) -> Optional[Prediction]:
        """Get a single prediction by ID."""
        async with self.db.session() as session:
            result = await session.execute(
                select(Prediction).where(Prediction.id == prediction_id)
            )
            return result.scalar_one_or_none()

    async def get_prediction_for_user(
        self, prediction_id: UUID, user_id: UUID
    ) -> Optional[Prediction]:
        """Get a prediction only when its workflow run belongs to the user."""
        async with self.db.session() as session:
            result = await session.execute(
                select(Prediction)
                .join(WorkflowRun, WorkflowRun.id == Prediction.workflow_run_id)
                .where(Prediction.id == prediction_id)
                .where(WorkflowRun.user_id == user_id)
            )
            return result.scalar_one_or_none()

    async def get_predictions_for_run(
        self, run_id: UUID
    ) -> List[Prediction]:
        """Get all predictions for a workflow run, ordered by attempt number."""
        async with self.db.session() as session:
            result = await session.execute(
                select(Prediction)
                .where(Prediction.workflow_run_id == run_id)
                .order_by(Prediction.attempt_no.asc(), Prediction.created_at.asc())
            )
            return list(result.scalars().all())

    async def list_predictions_for_user(
        self,
        user_id: UUID,
        *,
        limit: int = 50,
        offset: int = 0,
        status: Optional[str] = None,
    ) -> tuple[List[Prediction], int]:
        """Return a user-scoped page of predictions and the total count."""
        filters = [WorkflowRun.user_id == user_id]
        if status is not None:
            filters.append(WorkflowRun.status == status)
        async with self.db.session() as session:
            total = await session.scalar(
                select(func.count(Prediction.id))
                .join(WorkflowRun, WorkflowRun.id == Prediction.workflow_run_id)
                .where(*filters)
            )
            result = await session.execute(
                select(Prediction)
                .join(WorkflowRun, WorkflowRun.id == Prediction.workflow_run_id)
                .where(*filters)
                .order_by(
                    Prediction.created_at.desc(),
                    Prediction.id.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
            return list(result.scalars().all()), int(total or 0)

    # ============ IDEMPOTENCY ============
    async def acquire_idempotency_record(
        self,
        *,
        user_id: UUID,
        endpoint: str,
        idempotency_key: str,
        request_hash: str,
        retention_hours: int = IDEMPOTENCY_RETENTION_HOURS,
    ) -> IdempotencyAcquisition:
        """Atomically acquire an idempotency key or classify an existing row.

        PostgreSQL's unique constraint plus ``INSERT ... ON CONFLICT DO
        NOTHING`` make acquisition atomic across workers. Existing rows are
        read with ``SELECT ... FOR UPDATE`` so completion and expiry reclamation
        serialize with concurrent retries.
        """
        now = datetime.utcnow()
        expires_at = now + timedelta(hours=retention_hours)

        for _ in range(3):
            async with self.db.session() as session:
                inserted_id = (
                    await session.execute(
                        pg_insert(IdempotencyRecord)
                        .values(
                            user_id=user_id,
                            endpoint=endpoint,
                            idempotency_key=idempotency_key,
                            request_hash=request_hash,
                            status="processing",
                            created_at=now,
                            updated_at=now,
                            expires_at=expires_at,
                        )
                        .on_conflict_do_nothing(
                            constraint="uq_idempotency_user_endpoint_key"
                        )
                        .returning(IdempotencyRecord.id)
                    )
                ).scalar_one_or_none()
                if inserted_id is not None:
                    return IdempotencyAcquisition(state="acquired")

                record = (
                    await session.execute(
                        select(IdempotencyRecord)
                        .where(IdempotencyRecord.user_id == user_id)
                        .where(IdempotencyRecord.endpoint == endpoint)
                        .where(
                            IdempotencyRecord.idempotency_key == idempotency_key
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if record is None:
                    # The conflicting row was purged between INSERT and
                    # SELECT; retry the atomic acquisition.
                    continue

                if record.expires_at <= now:
                    record.request_hash = request_hash
                    record.status = "processing"
                    record.response_status_code = None
                    record.response_body = None
                    record.created_at = now
                    record.updated_at = now
                    record.expires_at = expires_at
                    return IdempotencyAcquisition(state="acquired")

                if record.request_hash != request_hash:
                    return IdempotencyAcquisition(
                        state="mismatch", record=record
                    )
                if record.status == "completed":
                    return IdempotencyAcquisition(
                        state="replay", record=record
                    )
                return IdempotencyAcquisition(state="in_progress", record=record)

        # Extremely unlikely repeated purge race; report in-progress safely.
        return IdempotencyAcquisition(state="in_progress")

    async def complete_idempotency_record(
        self,
        *,
        user_id: UUID,
        endpoint: str,
        idempotency_key: str,
        request_hash: str,
        response_status_code: int,
        response_body: dict[str, Any],
        retention_hours: int = IDEMPOTENCY_RETENTION_HOURS,
    ) -> bool:
        """Store a completed response for replay; only the owner can complete."""
        now = datetime.utcnow()
        async with self.db.session() as session:
            result = await session.execute(
                update(IdempotencyRecord)
                .where(IdempotencyRecord.user_id == user_id)
                .where(IdempotencyRecord.endpoint == endpoint)
                .where(IdempotencyRecord.idempotency_key == idempotency_key)
                .where(IdempotencyRecord.request_hash == request_hash)
                .where(IdempotencyRecord.status == "processing")
                .values(
                    status="completed",
                    response_status_code=response_status_code,
                    response_body=response_body,
                    updated_at=now,
                    expires_at=now + timedelta(hours=retention_hours),
                )
            )
            return bool(result.rowcount)

    async def release_idempotency_record(
        self,
        *,
        user_id: UUID,
        endpoint: str,
        idempotency_key: str,
        request_hash: str,
    ) -> bool:
        """Delete only this request's unfinished processing reservation."""
        async with self.db.session() as session:
            result = await session.execute(
                delete(IdempotencyRecord)
                .where(IdempotencyRecord.user_id == user_id)
                .where(IdempotencyRecord.endpoint == endpoint)
                .where(IdempotencyRecord.idempotency_key == idempotency_key)
                .where(IdempotencyRecord.request_hash == request_hash)
                .where(IdempotencyRecord.status == "processing")
            )
            return bool(result.rowcount)

    async def purge_expired_idempotency_records(
        self, now: Optional[datetime] = None
    ) -> int:
        """Delete expired records; safe to run from a scheduled maintenance job."""
        cutoff = now or datetime.utcnow()
        async with self.db.session() as session:
            result = await session.execute(
                delete(IdempotencyRecord).where(
                    IdempotencyRecord.expires_at <= cutoff
                )
            )
            return int(result.rowcount or 0)

    async def get_latest_prediction_for_run(
        self, run_id: UUID
    ) -> Optional[Prediction]:
        """Get the latest (highest attempt) prediction for a workflow run."""
        async with self.db.session() as session:
            result = await session.execute(
                select(Prediction)
                .where(Prediction.workflow_run_id == run_id)
                .order_by(Prediction.attempt_no.desc(), Prediction.created_at.desc())
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def get_human_reviews_for_run(
        self, run_id: UUID
    ) -> List[HumanReview]:
        """Get all human reviews for a workflow run, ordered by creation time."""
        async with self.db.session() as session:
            result = await session.execute(
                select(HumanReview)
                .where(HumanReview.workflow_run_id == run_id)
                .order_by(HumanReview.created_at.asc())
            )
            return list(result.scalars().all())

    async def get_human_reviews_for_prediction(
        self, prediction_id: UUID
    ) -> List[HumanReview]:
        """Get all human reviews for a specific prediction."""
        async with self.db.session() as session:
            result = await session.execute(
                select(HumanReview)
                .where(HumanReview.prediction_id == prediction_id)
                .order_by(HumanReview.created_at.asc())
            )
            return list(result.scalars().all())

    # ============ HUMAN REVIEWS ============
    async def create_human_review(self, run_id: UUID, reviewer_id: UUID, mode: str,
                                  decision: str, prediction_id: UUID = None,
                                  comment: str = None, edited_fields: dict = None,
                                  payload_snapshot: dict = None) -> HumanReview:
        async with self.db.session() as session:
            review = HumanReview(
                workflow_run_id=run_id,
                prediction_id=prediction_id,
                reviewer_id=reviewer_id,
                mode=mode,
                decision=decision,
                comment=comment,
                edited_fields=edited_fields or {},
                payload_snapshot=payload_snapshot or {}
            )
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review