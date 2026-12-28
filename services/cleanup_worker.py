"""Background cleanup worker with claim leases and health state.

The worker is deliberately small: PostgreSQL is the queue, and each job is
claimed with an atomic conditional UPDATE. Multiple API processes or dedicated
worker processes can therefore run this loop concurrently without processing a
job twice. A crashed worker stops renewing its lease; the job becomes visible to
another worker after ``CLEANUP_WORKER_LEASE_SECONDS``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from Config.settings import get_settings
from database.database import Database, get_database
from database.service import DatabaseService
from services.document_cleanup_service import DocumentCleanupService

logger = logging.getLogger(__name__)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class CleanupWorker:
    def __init__(
        self,
        db: Database | None = None,
        *,
        poll_seconds: float | None = None,
        batch_size: int | None = None,
        lease_seconds: int | None = None,
        health_stale_seconds: int | None = None,
        idempotency_purge_interval_seconds: int | None = None,
    ) -> None:
        settings = get_settings()
        self.db = db or get_database()
        self.service = DocumentCleanupService(self.db)
        self.poll_seconds = max(
            0.1, float(poll_seconds or settings.cleanup_worker_poll_seconds)
        )
        self.batch_size = max(1, int(batch_size or settings.cleanup_worker_batch_size))
        self.lease_seconds = max(
            10, int(lease_seconds or settings.cleanup_worker_lease_seconds)
        )
        self.health_stale_seconds = max(
            10,
            int(health_stale_seconds or settings.cleanup_worker_health_stale_seconds),
        )
        configured_purge_interval = (
            settings.idempotency_purge_interval_seconds
            if idempotency_purge_interval_seconds is None
            else idempotency_purge_interval_seconds
        )
        self.idempotency_purge_interval_seconds = max(
            0, int(configured_purge_interval)
        )

        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._running = False
        self._started_at: str | None = None
        self._last_poll_at: str | None = None
        self._last_success_at: str | None = None
        self._last_error: str | None = None
        self._last_batch_size = 0
        self._processed = 0
        self._completed = 0
        self._failed = 0
        self._last_idempotency_purge_at: float | None = None
        self._idempotency_records_purged = 0

    @property
    def running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stop_event = asyncio.Event()
        self._running = True
        self._started_at = self._started_at or _utcnow_iso()
        self._task = asyncio.create_task(self._loop(), name="cleanup-worker")
        logger.info(
            "cleanup_worker_started poll_seconds=%s batch_size=%s lease_seconds=%s",
            self.poll_seconds,
            self.batch_size,
            self.lease_seconds,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        self._running = False
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=max(5.0, self.poll_seconds + 2))
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info("cleanup_worker_stopped")

    async def run_once(self) -> list[dict[str, Any]]:
        """Process one due batch. Used by tests and ``--once`` deployments."""
        self._last_poll_at = _utcnow_iso()
        try:
            results = await self.service.process_due_jobs(limit=self.batch_size)
            await self._maybe_purge_expired_idempotency()
        except Exception as error:
            self._last_error = type(error).__name__
            logger.exception("cleanup_worker_batch_failed")
            raise
        self._last_batch_size = len(results)
        self._processed += len(results)
        for result in results:
            if result.get("status") == "completed":
                self._completed += 1
            elif result.get("status") == "failed":
                self._failed += 1
        # A successful empty poll still proves the worker/database path is
        # healthy and must clear a previous transient error.
        self._last_success_at = _utcnow_iso()
        self._last_error = None
        if results:
            logger.info(
                "cleanup_worker_batch processed=%s completed=%s failed=%s",
                len(results),
                sum(1 for item in results if item.get("status") == "completed"),
                sum(1 for item in results if item.get("status") == "failed"),
            )
        return results

    async def _maybe_purge_expired_idempotency(self) -> int:
        """Delete expired idempotency rows at most once per configured interval."""
        interval = self.idempotency_purge_interval_seconds
        if interval <= 0:
            return 0
        now = time.monotonic()
        if (
            self._last_idempotency_purge_at is not None
            and now - self._last_idempotency_purge_at < interval
        ):
            return 0
        self._last_idempotency_purge_at = now
        purged = await DatabaseService(self.db).purge_expired_idempotency_records()
        self._idempotency_records_purged += purged
        if purged:
            logger.info("idempotency_records_purged count=%s", purged)
        return purged

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception:
                # Errors are already logged and reflected in health. Keep the
                # loop alive; transient database outages should not kill the
                # worker permanently.
                pass
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.poll_seconds
                )
            except asyncio.TimeoutError:
                continue

    def health(self, *, enabled: bool | None = None) -> dict[str, Any]:
        settings = get_settings()
        enabled = (
            settings.cleanup_worker_enabled if enabled is None else bool(enabled)
        )
        now = datetime.now(timezone.utc)
        last_poll = None
        if self._last_poll_at:
            try:
                last_poll = datetime.fromisoformat(self._last_poll_at)
            except ValueError:
                last_poll = None
        stale = (
            last_poll is None
            or (now - last_poll).total_seconds() > self.health_stale_seconds
        )
        healthy = bool(
            enabled
            and self.running
            and not stale
            and self._last_error is None
        )
        if not enabled:
            status = "disabled"
        elif not self.running:
            status = "stopped"
        elif stale:
            status = "stale"
        elif self._last_error is not None:
            status = "degraded"
        else:
            status = "running"
        return {
            "status": status,
            "healthy": healthy,
            "enabled": enabled,
            "running": self.running,
            "started_at": self._started_at,
            "last_poll_at": self._last_poll_at,
            "last_success_at": self._last_success_at,
            "last_error": self._last_error,
            "last_batch_size": self._last_batch_size,
            "processed": self._processed,
            "completed": self._completed,
            "failed": self._failed,
            "idempotency_records_purged": self._idempotency_records_purged,
            "poll_seconds": self.poll_seconds,
            "batch_size": self.batch_size,
            "lease_seconds": self.lease_seconds,
        }


_worker: CleanupWorker | None = None


def get_cleanup_worker(db: Database | None = None) -> CleanupWorker:
    global _worker
    if _worker is None:
        _worker = CleanupWorker(db)
    return _worker


async def start_cleanup_worker(db: Database | None = None) -> CleanupWorker:
    worker = get_cleanup_worker(db)
    await worker.start()
    return worker


async def stop_cleanup_worker() -> None:
    global _worker
    worker = _worker
    if worker is not None:
        await worker.stop()


def get_worker_health() -> dict[str, Any]:
    settings = get_settings()
    if not settings.cleanup_worker_enabled:
        return {
            "status": "disabled",
            "healthy": True,
            "enabled": False,
            "running": False,
        }
    if _worker is None:
        return {
            "status": "stopped",
            "healthy": False,
            "enabled": True,
            "running": False,
        }
    return _worker.health(enabled=True)
