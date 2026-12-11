"""Cleanup worker, lease recovery, and index-retention integration tests."""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

from database.database import Database
from database.index_store import IndexStore
from database.models import User
from database.service import DatabaseService
from graph.state import create_prediction_state
from services import pdf_inestion_services as ingestion
from services.cleanup_worker import CleanupWorker
from services.document_cleanup_service import (
    DocumentCleanupService,
    retry_delay_seconds,
)
from services.index_retention_service import IndexRetentionService

PDF_FIXTURE = Path(__file__).parents[1] / "test_literature.pdf"


def _create_user(test_engine, prefix: str = "worker") -> UUID:
    with test_engine.begin() as conn:
        return conn.execute(
            insert(User)
            .values(
                email=f"{prefix}_{uuid4().hex[:12]}@example.com",
                hashed_password="x",
            )
            .returning(User.id)
        ).scalar_one()


def _upload(db: Database, test_engine, tmp_path: Path) -> tuple[UUID, UUID, dict]:
    user_id = _create_user(test_engine)
    pdf_path = tmp_path / f"retention_{uuid4().hex[:8]}.pdf"
    shutil.copyfile(PDF_FIXTURE, pdf_path)
    service = DatabaseService(db)
    state = create_prediction_state(
        "CCBr.[Na+].[C-][N+]#N", {"solvent": "DMF"}, "SN2", [str(pdf_path)]
    )
    result = ingestion.pdf_upload(state, str(user_id), service)
    ingestion_result = result["ingestion_results"][0]
    assert ingestion_result["success"] is True
    return user_id, UUID(ingestion_result["db_document_id"]), result


def _document_state(test_engine, document_id: UUID) -> dict:
    with test_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT indexing_version, indexing_status, deletion_status "
                "FROM documents WHERE id = :document_id"
            ),
            {"document_id": document_id},
        ).one()
    return {
        "indexing_version": row.indexing_version,
        "indexing_status": row.indexing_status,
        "deletion_status": row.deletion_status,
    }


async def _claim_job(
    service: DatabaseService, job_id: UUID, *, lease_seconds: int = 300
):
    return await service.claim_cleanup_job(
        job_id, lease_seconds=lease_seconds
    )


def test_claim_is_atomic_lease_is_recoverable_and_exhaustion_is_final(
    test_database_url, test_engine
):
    db = Database(test_database_url)
    db.initialize()
    service = DatabaseService(db)
    user_id = _create_user(test_engine, "claim")

    async def exercise():
        job = await service.create_cleanup_job(
            user_id=user_id, document_id=None, kind="user"
        )
        first, second = await asyncio.gather(
            _claim_job(service, job.id),
            _claim_job(service, job.id),
        )
        assert sum(item is not None for item in (first, second)) == 1

        claimed = first or second
        assert claimed.status == "in_progress"
        assert claimed.attempts == 1

        # A live lease cannot be stolen.
        assert await _claim_job(service, job.id) is None

        # Simulate a crashed worker by expiring the lease.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE cleanup_jobs SET updated_at = "
                    "timezone('utc', now()) - interval '20 seconds' "
                    "WHERE id = :job_id"
                ),
                {"job_id": job.id},
            )

        recovered = await _claim_job(service, job.id, lease_seconds=1)
        assert recovered is not None
        assert recovered.attempts == 2

        before = await service.get_cleanup_job(job.id)
        await service.touch_cleanup_job(job.id)
        after = await service.get_cleanup_job(job.id)
        assert after.updated_at >= before.updated_at

        # Exhausted jobs are never claimable, even with force=True.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE cleanup_jobs SET attempts = max_attempts, "
                    "status = 'failed', updated_at = timezone('utc', now()) "
                    "WHERE id = :job_id"
                ),
                {"job_id": job.id},
            )
        assert await service.claim_cleanup_job(
            job.id, lease_seconds=1, force=True
        ) is None

        # A crash on the final attempt is reaped as a visible failure.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE cleanup_jobs SET status = 'in_progress', "
                    "attempts = max_attempts, updated_at = "
                    "timezone('utc', now()) - interval '20 seconds' "
                    "WHERE id = :job_id"
                ),
                {"job_id": job.id},
            )
        assert await service.reap_exhausted_cleanup_jobs(lease_seconds=1) >= 1
        reaped = await service.get_cleanup_job(job.id)
        assert reaped.status == "failed"
        assert reaped.next_attempt_at is None

    try:
        asyncio.run(exercise())
    finally:
        asyncio.run(db.close())


def test_scheduled_retry_is_not_processed_until_due(
    test_database_url, test_engine
):
    db = Database(test_database_url)
    db.initialize()
    service = DatabaseService(db)
    user_id = _create_user(test_engine, "scheduled")

    async def exercise():
        job = await service.create_cleanup_job(
            user_id=user_id, document_id=None, kind="user"
        )
        await service.update_cleanup_job(
            job.id,
            status="failed",
            next_attempt_at=datetime.utcnow() + timedelta(hours=1),
            error="simulated retryable failure",
        )
        results = await DocumentCleanupService(db).process_due_jobs(limit=10)
        assert results == []
        refreshed = await service.get_cleanup_job(job.id)
        assert refreshed.status == "failed"
        assert refreshed.attempts == 0

    try:
        asyncio.run(exercise())
    finally:
        asyncio.run(db.close())


def test_worker_processes_job_and_reports_health(test_database_url, test_engine):
    db = Database(test_database_url)
    db.initialize()
    service = DatabaseService(db)
    user_id = _create_user(test_engine, "worker_health")

    async def exercise():
        job = await service.create_cleanup_job(
            user_id=user_id, document_id=None, kind="user"
        )
        worker = CleanupWorker(
            db, poll_seconds=0.1, batch_size=20, lease_seconds=30
        )
        results = await worker.run_once()
        target = [
            result for result in results if result.get("job_id") == str(job.id)
        ]
        assert len(target) == 1
        assert target[0]["status"] == "completed"
        refreshed = await service.get_cleanup_job(job.id)
        assert refreshed.status == "completed"
        health = worker.health(enabled=True)
        assert health["processed"] >= 1
        assert health["completed"] >= 1
        assert health["failed"] == 0
        assert health["status"] == "stopped"

    try:
        asyncio.run(exercise())
    finally:
        asyncio.run(db.close())


def test_worker_retries_with_exponential_backoff_then_exhausts(
    test_database_url, test_engine, monkeypatch
):
    from Config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "cleanup_retry_delay_seconds", 2)
    monkeypatch.setattr(settings, "cleanup_retry_max_delay_seconds", 8)

    db = Database(test_database_url)
    db.initialize()
    service = DatabaseService(db)
    user_id = _create_user(test_engine, "backoff")

    async def failing_cleanup(user_id):
        raise RuntimeError("simulated worker crash")

    async def exercise():
        job = await service.create_cleanup_job(
            user_id=user_id,
            document_id=None,
            kind="user",
            max_attempts=2,
        )
        worker = CleanupWorker(
            db, poll_seconds=0.1, batch_size=20, lease_seconds=30
        )
        worker.service.cleanup_user = failing_cleanup

        first = [
            result
            for result in await worker.run_once()
            if result.get("job_id") == str(job.id)
        ]
        assert first[0]["status"] == "failed"
        assert first[0]["attempts"] == 1
        assert first[0]["retryable"] is True
        assert first[0]["retry_delay_seconds"] == 2

        # Move the scheduled retry into the past so the next poll claims it.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE cleanup_jobs SET next_attempt_at = "
                    "timezone('utc', now()) - interval '1 second' "
                    "WHERE id = :job_id"
                ),
                {"job_id": job.id},
            )

        second = [
            result
            for result in await worker.run_once()
            if result.get("job_id") == str(job.id)
        ]
        assert second[0]["attempts"] == 2
        assert second[0]["retryable"] is False
        assert second[0]["retry_delay_seconds"] is None

        refreshed = await service.get_cleanup_job(job.id)
        assert refreshed.status == "failed"
        assert refreshed.next_attempt_at is None
        assert refreshed.attempts == refreshed.max_attempts
        assert await worker.run_once() == []

    try:
        asyncio.run(exercise())
    finally:
        asyncio.run(db.close())


def test_retry_delay_is_bounded_exponential():
    assert retry_delay_seconds(1, base_seconds=5, max_seconds=60) == 5
    assert retry_delay_seconds(2, base_seconds=5, max_seconds=60) == 10
    assert retry_delay_seconds(3, base_seconds=5, max_seconds=60) == 20
    assert retry_delay_seconds(10, base_seconds=5, max_seconds=60) == 60
    assert retry_delay_seconds(10_000, base_seconds=5, max_seconds=60) == 60


def test_retention_plan_without_scope_filters_handles_null_parameters(
    test_database_url,
):
    db = Database(test_database_url)
    db.initialize()

    async def exercise():
        try:
            report = await IndexRetentionService(db).plan(
                min_age_days=7, keep_versions=0, limit=5
            )
            assert report["filters"]["user_id"] is None
            assert report["filters"]["document_id"] is None
            assert isinstance(report["candidates"], list)
            assert isinstance(report["summary"], dict)
            assert report["dry_run"] is True
        finally:
            await db.close()

    asyncio.run(exercise())


def test_retention_protects_active_and_repairing_versions_and_is_idempotent(
    test_database_url, test_engine, tmp_path
):
    db = Database(test_database_url)
    db.initialize()
    store = IndexStore(db)
    user_id, document_id, upload = _upload(db, test_engine, tmp_path)
    active_version = upload["ingestion_results"][0]["indexing_version"]
    old_version = f"v0-retention-{uuid4().hex[:8]}"
    protected_version = f"v0-pending-{uuid4().hex[:8]}"
    chunk_id = f"old-chunk-{uuid4().hex}"

    async def setup():
        old = await store.upsert_manifest(
            user_id=user_id,
            document_id=document_id,
            indexing_version=old_version,
            indexing_fingerprint="f" * 64,
            expected_chunk_count=1,
            embedding_model="deterministic",
            embedding_model_revision="test",
            embedding_dimension=384,
            configuration={},
            status="complete",
            expected_chunks=[
                {
                    "chunk_id": chunk_id,
                    "chunk_index": 0,
                    "content_hash": "a" * 64,
                    "page_number": 1,
                    "token_count": 1,
                }
            ],
        )
        await store.upsert_chunks(
            user_id=user_id,
            document_id=document_id,
            indexing_version=old_version,
            chunks=[
                {
                    "chunk_id": chunk_id,
                    "chunk_text": "obsolete text",
                    "page_number": 1,
                    "chunk_index": 0,
                    "content_hash": "a" * 64,
                    "token_count": 1,
                }
            ],
        )
        await store.upsert_embeddings(
            user_id=user_id,
            document_id=document_id,
            indexing_version=old_version,
            embedding_model="deterministic",
            embedding_model_revision="test",
            embeddings=[
                {"chunk_id": chunk_id, "embedding": [0.01] * 384}
            ],
        )
        protected_manifest = await store.upsert_manifest(
            user_id=user_id,
            document_id=document_id,
            indexing_version=protected_version,
            indexing_fingerprint="e" * 64,
            expected_chunk_count=0,
            embedding_model="deterministic",
            embedding_model_revision="test",
            embedding_dimension=384,
            configuration={},
            status="pending",
        )
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE index_manifests SET updated_at = "
                    "timezone('utc', now()) - interval '30 days' "
                    "WHERE id IN (:old_id, :protected_id)"
                ),
                {
                    "old_id": old.id,
                    "protected_id": protected_manifest.id,
                },
            )

        retention = IndexRetentionService(db)
        report = await retention.plan(
            user_id=user_id,
            document_id=document_id,
            min_age_days=7,
            keep_versions=0,
        )
        versions = {
            candidate["indexing_version"]
            for candidate in report["candidates"]
        }
        assert old_version in versions
        assert active_version not in versions
        assert protected_version not in versions
        assert report["summary"]["embeddings"] >= 1
        assert report["summary"]["chunks"] >= 1

        # Deleting an active version is refused even when requested directly.
        active_manifest = await store.get_manifest(
            document_id, user_id, active_version
        )
        refused = await retention.delete_candidate(
            {
                "id": active_manifest.id,
                "user_id": user_id,
                "document_id": document_id,
                "indexing_version": active_version,
            },
            confirm=True,
        )
        assert refused == {"deleted": False, "reason": "active_version"}

        # A document that is rebuilding protects all of its inactive versions.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE documents SET indexing_status = 'indexing' "
                    "WHERE id = :document_id"
                ),
                {"document_id": document_id},
            )
        rebuilding = await retention.plan(
            user_id=user_id,
            document_id=document_id,
            min_age_days=7,
            keep_versions=0,
        )
        assert rebuilding["candidates"] == []
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE documents SET indexing_status = 'indexed' "
                    "WHERE id = :document_id"
                ),
                {"document_id": document_id},
            )

        applied = await retention.apply(
            user_id=user_id,
            document_id=document_id,
            min_age_days=7,
            keep_versions=0,
            batch_size=10,
            max_batches=3,
            confirm=True,
        )
        assert applied["summary"]["deleted_versions"] == 1
        assert applied["summary"]["deleted_chunks"] >= 1
        assert applied["summary"]["deleted_embeddings"] >= 1

        counts = await store.document_index_counts(
            user_id=user_id, document_id=document_id
        )
        assert counts["chunks"] > 0
        assert counts["embeddings"] > 0
        assert await store.get_manifest(
            document_id, user_id, active_version
        ) is not None
        assert await store.get_manifest(
            document_id, user_id, old_version
        ) is None
        assert await store.get_manifest(
            document_id, user_id, protected_version
        ) is not None

        second = await retention.apply(
            user_id=user_id,
            document_id=document_id,
            min_age_days=7,
            keep_versions=0,
            batch_size=10,
            max_batches=3,
            confirm=True,
        )
        assert second["summary"]["deleted_versions"] == 0

        async with db.session() as session:
            audit_count = await session.scalar(
                text(
                    "SELECT count(*) FROM audit_logs "
                    "WHERE user_id = :user_id "
                    "AND action = 'index_version_retention_deleted'"
                ),
                {"user_id": user_id},
            )
        assert int(audit_count) == 1

    try:
        asyncio.run(setup())
    finally:
        asyncio.run(db.close())
