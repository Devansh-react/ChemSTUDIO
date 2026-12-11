"""Retryable, user-scoped document and account cleanup for pgvector indexes."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from Config.settings import get_settings
from database.database import Database
from database.index_store import IndexStore
from database.models import ApiKey, CleanupJob, Document, User
from database.service import DatabaseService
from services.pdf_inestion_services import resolve_storage_path


logger = logging.getLogger(__name__)


class CleanupError(RuntimeError):
    """A retryable cleanup failure with sanitized metadata."""


def _safe_error(error: Exception) -> str:
    message = str(error).strip()
    if not message or len(message) > 500:
        return "Cleanup step failed."
    # Do not persist absolute filesystem paths or secrets in retry records.
    if "\\" in message or "/" in message:
        return "Cleanup step failed."
    return message


def retry_delay_seconds(
    attempts: int,
    *,
    base_seconds: int,
    max_seconds: int,
) -> int:
    """Exponential backoff with a hard ceiling.

    ``attempts`` is the number of attempts already recorded, including the one
    that just failed. Delays therefore start at ``base_seconds`` for the first
    failure and double until ``max_seconds``.
    """
    exponent = max(0, int(attempts) - 1)
    # Guard against an absurd exponent if a job is corrupted.
    exponent = min(exponent, 20)
    return min(max(1, int(max_seconds)), max(1, int(base_seconds)) * (2**exponent))


class DocumentCleanupService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.db_service = DatabaseService(db)
        self.store = IndexStore(db)
        self.settings = get_settings()

    async def schedule_document_deletion(
        self, *, document_id: UUID, user_id: UUID
    ) -> tuple[Document | None, CleanupJob | None]:
        document = await self.db_service.mark_document_deletion_pending(
            document_id, user_id
        )
        if document is None:
            return None, None
        job = await self.db_service.create_cleanup_job(
            user_id=user_id,
            document_id=document.id,
            kind="document",
            max_attempts=self.settings.cleanup_max_retries,
        )
        return document, job

    async def schedule_user_deletion(
        self, user_id: UUID, *, deactivate: bool = True
    ) -> list[CleanupJob]:
        """Schedule every document, then a final user-namespace cleanup job."""
        documents = await self.db_service.list_user_documents_for_cleanup(user_id)
        jobs: list[CleanupJob] = []
        for document in documents:
            _, job = await self.schedule_document_deletion(
                document_id=document.id, user_id=user_id
            )
            if job is not None:
                jobs.append(job)

        if deactivate:
            async with self.db.session() as session:
                await session.execute(
                    update(User)
                    .where(User.id == user_id)
                    .values(is_active=False, updated_at=datetime.utcnow())
                )
                await session.execute(
                    update(ApiKey)
                    .where(ApiKey.user_id == user_id)
                    .where(ApiKey.revoked_at.is_(None))
                    .values(revoked_at=datetime.utcnow())
                )
                await session.commit()

        user_job = await self.db_service.create_cleanup_job(
            user_id=user_id,
            document_id=None,
            kind="user",
            max_attempts=self.settings.cleanup_max_retries,
        )
        jobs.append(user_job)
        return jobs

    async def _delete_file(self, user_id: UUID, object_key: str) -> None:
        try:
            path = resolve_storage_path(user_id, object_key)
        except ValueError as error:
            raise CleanupError("Stored file is outside the user namespace.") from error
        if path.exists():
            if not path.is_file():
                raise CleanupError("Stored document path is not a file.")
            path.unlink()

    async def cleanup_document(
        self, *, user_id: UUID, document_id: UUID
    ) -> dict[str, Any]:
        async with self.db.session() as session:
            result = await session.execute(
                select(Document)
                .where(Document.id == document_id)
                .where(Document.user_id == user_id)
            )
            document = result.scalar_one_or_none()

        if document is None:
            return {"document_deleted": True, "already_missing": True}

        await self.db_service.set_deletion_status(
            document_id, user_id, "cleanup_in_progress"
        )

        # Relational first, filesystem last. Retrying any step is safe.
        deleted = await self.store.delete_document_index_data(
            user_id=user_id, document_id=document_id
        )

        await self._delete_file(user_id, document.object_key)

        counts = await self.store.document_index_counts(
            user_id=user_id, document_id=document_id
        )
        if any(value != 0 for value in counts.values()):
            raise CleanupError("Index records remain after cleanup.")

        try:
            path = resolve_storage_path(user_id, document.object_key)
            if path.exists():
                raise CleanupError("Stored file remains after cleanup.")
        except ValueError as error:
            raise CleanupError("Stored file path is invalid.") from error

        async with self.db.session() as session:
            await session.execute(
                update(Document)
                .where(Document.id == document_id)
                .where(Document.user_id == user_id)
                .values(
                    deletion_status="deleted",
                    chunk_count=0,
                    indexing_status="failed",
                    ingestion_status="failed",
                    updated_at=datetime.utcnow(),
                )
            )
            await session.commit()

        return {
            "document_deleted": True,
            "deleted_records": deleted,
            "remaining_records": counts,
        }

    async def cleanup_user(self, user_id: UUID) -> dict[str, Any]:
        # Per-document jobs are the unit of retry. The user job only removes
        # the now-empty directory and verifies no live documents remain.
        async with self.db.session() as session:
            result = await session.execute(
                select(Document.id)
                .where(Document.user_id == user_id)
                .where(Document.deletion_status != "deleted")
                .limit(1)
            )
            if result.scalar_one_or_none() is not None:
                raise CleanupError("User document cleanup is not complete.")

        import os

        root = Path(
            os.getenv("CHEMSTUDIO_UPLOAD_DIRECTORY", self.settings.upload_directory)
        ).expanduser().resolve()
        user_directory = (root / str(user_id)).resolve()
        try:
            user_directory.relative_to(root)
        except ValueError as error:
            raise CleanupError("User storage directory is invalid.") from error

        if user_directory.exists():
            for path in user_directory.rglob("*"):
                if path.is_file():
                    path.unlink()
            for path in sorted(user_directory.rglob("*"), reverse=True):
                if path.is_dir():
                    path.rmdir()
            user_directory.rmdir()

        return {"user_cleanup": True, "directory_removed": not user_directory.exists()}

    async def process_job(self, job_id: UUID) -> dict[str, Any]:
        """Process one job immediately, preserving the manual API contract.

        Explicit processing ignores the scheduled retry delay so an operator or
        an API background task can retry without waiting, but it still refuses
        exhausted jobs and jobs leased by another worker.
        """
        job = await self.db_service.get_cleanup_job(job_id)
        if job is None:
            return {"processed": False, "reason": "job_not_found"}
        if job.status == "completed":
            return {"processed": True, "status": "completed", "already": True}

        claimed = await self.db_service.claim_cleanup_job(
            job_id,
            lease_seconds=self.settings.cleanup_worker_lease_seconds,
            force=True,
        )
        if claimed is None:
            refreshed = await self.db_service.get_cleanup_job(job_id)
            reason = "not_claimable"
            if refreshed is not None and refreshed.attempts >= refreshed.max_attempts:
                reason = "retry_exhausted"
            return {
                "processed": False,
                "reason": reason,
                "status": refreshed.status if refreshed else None,
            }
        return await self._run_claimed_job(claimed)

    async def _run_claimed_job(self, job: CleanupJob) -> dict[str, Any]:
        heartbeat_interval = max(
            5.0, float(self.settings.cleanup_worker_lease_seconds) / 3.0
        )

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(heartbeat_interval)
                try:
                    await self.db_service.touch_cleanup_job(job.id)
                except Exception:
                    logger.exception("Cleanup heartbeat failed for %s", job.id)

        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            if job.kind == "user":
                result = await self.cleanup_user(job.user_id)
            else:
                if job.document_id is None:
                    raise CleanupError("Document cleanup job has no document ID.")
                result = await self.cleanup_document(
                    user_id=job.user_id, document_id=job.document_id
                )
                await self.db_service.set_deletion_status(
                    job.document_id, job.user_id, "deleted"
                )
            await self.db_service.update_cleanup_job(job.id, status="completed")
            await self.db_service.add_audit_log(
                user_id=job.user_id,
                action=(
                    "document_cleanup_completed"
                    if job.kind == "document"
                    else "user_cleanup_completed"
                ),
                resource_type=job.kind,
                resource_id=job.document_id,
                details={"job_id": str(job.id), "attempts": job.attempts},
            )
            return {
                "processed": True,
                "status": "completed",
                "job_id": str(job.id),
                "kind": job.kind,
                "result": result,
            }
        except Exception as error:
            logger.exception("Cleanup job %s failed", job.id)
            refreshed = await self.db_service.get_cleanup_job(job.id)
            attempts = refreshed.attempts if refreshed else max(1, job.attempts)
            limit = (refreshed.max_attempts if refreshed else job.max_attempts) or 10
            exhausted = attempts >= limit
            delay = retry_delay_seconds(
                attempts,
                base_seconds=self.settings.cleanup_retry_delay_seconds,
                max_seconds=self.settings.cleanup_retry_max_delay_seconds,
            )
            retry_at = datetime.utcnow() + timedelta(seconds=delay)
            await self.db_service.update_cleanup_job(
                job.id,
                status="failed",
                error=_safe_error(error),
                next_attempt_at=None if exhausted else retry_at,
                clear_next_attempt=exhausted,
            )
            if job.kind == "document" and job.document_id is not None:
                await self.db_service.set_deletion_status(
                    job.document_id, job.user_id, "cleanup_failed"
                )
            return {
                "processed": False,
                "status": "failed",
                "job_id": str(job.id),
                "kind": job.kind,
                "attempts": attempts,
                "max_attempts": limit,
                "retryable": not exhausted,
                "retry_delay_seconds": None if exhausted else delay,
                "error": _safe_error(error),
            }
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

    async def process_due_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        """Claim and process due jobs atomically, safe for concurrent workers."""
        reaped = await self.db_service.reap_exhausted_cleanup_jobs(
            lease_seconds=self.settings.cleanup_worker_lease_seconds,
        )
        if reaped:
            logger.warning("cleanup_jobs_reaped_exhausted count=%s", reaped)
        jobs = await self.db_service.claim_due_cleanup_jobs(
            limit=limit,
            lease_seconds=self.settings.cleanup_worker_lease_seconds,
        )
        return [await self._run_claimed_job(job) for job in jobs]

    async def find_orphans(
        self, *, limit: int = 500, offset: int = 0
    ) -> dict[str, list[dict[str, Any]]]:
        return await self.store.find_orphans(limit=limit, offset=offset)
