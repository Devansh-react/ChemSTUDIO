"""Safe retention for inactive indexing versions and orphan diagnostics.

Retention is conservative by design:

* the document's active ``indexing_version`` is never eligible;
* manifests that are pending/indexing/repair-required are never eligible;
* documents that are deleted or currently rebuilding are skipped;
* versions newer than ``INDEX_RETENTION_KEEP_VERSIONS`` are retained;
* a pre-deletion report is always produced, and apply requires confirmation.

Deletion runs one candidate per transaction with row locks and an audit log, so
rerunning an interrupted retention job is safe and idempotent.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select, text

from Config.settings import get_settings
from database.database import Database
from database.index_store import IndexStore
from database.models import (
    AuditLog,
    Document,
    DocumentChunk,
    DocumentEmbedding,
    IndexManifest,
)


logger = logging.getLogger(__name__)

_PROTECTED_MANIFEST_STATUSES = (
    "pending",
    "indexing",
    "repair_required",
)


class IndexRetentionService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.store = IndexStore(db)
        self.settings = get_settings()

    async def list_candidates(
        self,
        *,
        user_id: UUID | None = None,
        document_id: UUID | None = None,
        min_age_days: int | None = None,
        keep_versions: int | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return inactive versions that are old enough and not protected."""
        settings = get_settings()
        min_age = (
            settings.index_retention_min_age_days
            if min_age_days is None
            else int(min_age_days)
        )
        keep = (
            settings.index_retention_keep_versions
            if keep_versions is None
            else int(keep_versions)
        )
        batch_limit = (
            settings.index_retention_batch_size if limit is None else int(limit)
        )
        batch_limit = max(1, min(batch_limit, 1000))

        statement = text(
            """
            WITH ranked AS (
              SELECT
                manifest.id,
                manifest.user_id,
                manifest.document_id,
                manifest.indexing_version,
                manifest.status,
                manifest.expected_chunk_count,
                manifest.created_at,
                manifest.updated_at,
                document.indexing_version AS active_version,
                document.indexing_status,
                ROW_NUMBER() OVER (
                  PARTITION BY manifest.document_id
                  ORDER BY manifest.created_at DESC, manifest.id DESC
                ) AS inactive_rank
              FROM index_manifests manifest
              JOIN documents document
                ON document.id = manifest.document_id
               AND document.user_id = manifest.user_id
              WHERE manifest.indexing_version <> document.indexing_version
                AND manifest.status NOT IN ('pending','indexing','repair_required')
                AND document.deleted_at IS NULL
                AND document.deletion_status = 'active'
                AND document.indexing_status NOT IN ('indexing')
                AND manifest.updated_at <=
                    timezone('utc', now()) - make_interval(days => :min_age_days)
                AND (
                  CAST(:user_id AS uuid) IS NULL
                  OR manifest.user_id = CAST(:user_id AS uuid)
                )
                AND (
                  CAST(:document_id AS uuid) IS NULL
                  OR manifest.document_id = CAST(:document_id AS uuid)
                )
            )
            SELECT
              ranked.*,
              (
                SELECT count(*) FROM document_embeddings embedding
                WHERE embedding.user_id = ranked.user_id
                  AND embedding.document_id = ranked.document_id
                  AND embedding.indexing_version = ranked.indexing_version
              ) AS embedding_count,
              (
                SELECT count(*) FROM document_chunks chunk
                WHERE chunk.user_id = ranked.user_id
                  AND chunk.document_id = ranked.document_id
                  AND chunk.indexing_version = ranked.indexing_version
              ) AS chunk_count,
              (
                SELECT count(*) FROM index_manifest_chunks expected
                WHERE expected.manifest_id = ranked.id
              ) AS manifest_chunk_count,
              EXTRACT(
                EPOCH FROM (
                  timezone('utc', now()) - ranked.updated_at
                )
              ) / 86400.0 AS age_days
            FROM ranked
            WHERE ranked.inactive_rank > :keep_versions
            ORDER BY ranked.created_at, ranked.id
            LIMIT :limit OFFSET :offset
            """
        )
        params = {
            "min_age_days": max(0, min_age),
            "keep_versions": max(0, keep),
            "user_id": user_id,
            "document_id": document_id,
            "limit": batch_limit,
            "offset": max(0, int(offset)),
        }
        async with self.db.session() as session:
            rows = (await session.execute(statement, params)).mappings().all()
        return [dict(row) for row in rows]

    async def plan(
        self,
        *,
        user_id: UUID | None = None,
        document_id: UUID | None = None,
        min_age_days: int | None = None,
        keep_versions: int | None = None,
        limit: int | None = None,
        include_orphans: bool = True,
    ) -> dict[str, Any]:
        """Generate the report required before any retention deletion."""
        settings = get_settings()
        candidates = await self.list_candidates(
            user_id=user_id,
            document_id=document_id,
            min_age_days=min_age_days,
            keep_versions=keep_versions,
            limit=limit,
        )
        summary = {
            "candidate_count": len(candidates),
            "embeddings": sum(int(row["embedding_count"]) for row in candidates),
            "chunks": sum(int(row["chunk_count"]) for row in candidates),
            "manifest_chunks": sum(
                int(row["manifest_chunk_count"]) for row in candidates
            ),
        }
        report: dict[str, Any] = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dry_run": True,
            "filters": {
                "user_id": str(user_id) if user_id else None,
                "document_id": str(document_id) if document_id else None,
                "min_age_days": (
                    settings.index_retention_min_age_days
                    if min_age_days is None
                    else int(min_age_days)
                ),
                "keep_versions": (
                    settings.index_retention_keep_versions
                    if keep_versions is None
                    else int(keep_versions)
                ),
            },
            "summary": summary,
            "candidates": [
                {
                    **{
                        key: value
                        for key, value in row.items()
                        if key not in {"created_at", "updated_at"}
                    },
                    "id": str(row["id"]),
                    "user_id": str(row["user_id"]),
                    "document_id": str(row["document_id"]),
                    "created_at": row["created_at"].isoformat()
                    if row.get("created_at")
                    else None,
                    "updated_at": row["updated_at"].isoformat()
                    if row.get("updated_at")
                    else None,
                }
                for row in candidates
            ],
        }
        if include_orphans:
            orphans = await self.store.find_orphans(limit=50, offset=0)
            report["orphan_sample"] = {
                key: len(value) for key, value in orphans.items()
            }
        return report

    async def delete_candidate(
        self, candidate: dict[str, Any], *, confirm: bool = False
    ) -> dict[str, Any]:
        """Delete one inactive version atomically with an audit record."""
        if not confirm:
            raise ValueError("Retention deletion requires confirm=True.")

        manifest_id = candidate["id"]
        user_id = candidate["user_id"]
        document_id = candidate["document_id"]
        version = candidate["indexing_version"]

        async with self.db.session() as session:
            document = (
                await session.execute(
                    select(Document)
                    .where(Document.id == document_id)
                    .where(Document.user_id == user_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if document is None or document.deleted_at is not None:
                return {"deleted": False, "reason": "document_unavailable"}
            if document.indexing_version == version:
                return {"deleted": False, "reason": "active_version"}
            if document.indexing_status == "indexing":
                return {"deleted": False, "reason": "document_rebuilding"}

            manifest = (
                await session.execute(
                    select(IndexManifest)
                    .where(IndexManifest.id == manifest_id)
                    .where(IndexManifest.user_id == user_id)
                    .where(IndexManifest.document_id == document_id)
                    .where(IndexManifest.indexing_version == version)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if manifest is None:
                return {"deleted": False, "reason": "manifest_missing"}
            if manifest.status in _PROTECTED_MANIFEST_STATUSES:
                return {"deleted": False, "reason": "manifest_protected"}

            embeddings = await session.execute(
                delete(DocumentEmbedding)
                .where(DocumentEmbedding.user_id == user_id)
                .where(DocumentEmbedding.document_id == document_id)
                .where(DocumentEmbedding.indexing_version == version)
            )
            chunks = await session.execute(
                delete(DocumentChunk)
                .where(DocumentChunk.user_id == user_id)
                .where(DocumentChunk.document_id == document_id)
                .where(DocumentChunk.indexing_version == version)
            )
            manifests = await session.execute(
                delete(IndexManifest)
                .where(IndexManifest.id == manifest_id)
                .where(IndexManifest.user_id == user_id)
                .where(IndexManifest.document_id == document_id)
                .where(IndexManifest.indexing_version == version)
            )
            counts = {
                "embeddings": int(embeddings.rowcount or 0),
                "chunks": int(chunks.rowcount or 0),
                "manifests": int(manifests.rowcount or 0),
            }
            session.add(
                AuditLog(
                    user_id=user_id,
                    action="index_version_retention_deleted",
                    resource_type="index_version",
                    resource_id=document_id,
                    details={
                        "manifest_id": str(manifest_id),
                        "indexing_version": version,
                        "counts": counts,
                    },
                )
            )
            await session.commit()

        logger.info(
            "index_version_retention_deleted",
            extra={
                "job_id": str(manifest_id),
                "chunk_count": counts["chunks"],
            },
        )
        return {
            "deleted": True,
            "manifest_id": str(manifest_id),
            "document_id": str(document_id),
            "indexing_version": version,
            "counts": counts,
        }

    async def apply(
        self,
        *,
        user_id: UUID | None = None,
        document_id: UUID | None = None,
        min_age_days: int | None = None,
        keep_versions: int | None = None,
        batch_size: int | None = None,
        max_batches: int = 10,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Apply retention in bounded batches after generating the plan."""
        if not confirm:
            raise ValueError("Retention apply requires confirm=True.")
        settings = get_settings()
        batch = max(
            1,
            int(batch_size or settings.index_retention_batch_size),
        )
        report = await self.plan(
            user_id=user_id,
            document_id=document_id,
            min_age_days=min_age_days,
            keep_versions=keep_versions,
            limit=batch,
        )
        deleted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for _batch in range(max(1, max_batches)):
            candidates = await self.list_candidates(
                user_id=user_id,
                document_id=document_id,
                min_age_days=min_age_days,
                keep_versions=keep_versions,
                limit=batch,
            )
            if not candidates:
                break
            for candidate in candidates:
                try:
                    result = await self.delete_candidate(candidate, confirm=True)
                except Exception as error:
                    logger.exception(
                        "index_version_retention_failed manifest=%s",
                        candidate.get("id"),
                    )
                    skipped.append(
                        {
                            "manifest_id": str(candidate.get("id")),
                            "reason": type(error).__name__,
                        }
                    )
                    continue
                if result.get("deleted"):
                    deleted.append(result)
                else:
                    skipped.append(
                        {
                            "manifest_id": str(candidate.get("id")),
                            "reason": result.get("reason"),
                        }
                    )

        return {
            "dry_run": False,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "pre_delete_report": report,
            "deleted": deleted,
            "skipped": skipped,
            "summary": {
                "deleted_versions": len(deleted),
                "deleted_embeddings": sum(
                    int(item["counts"]["embeddings"]) for item in deleted
                ),
                "deleted_chunks": sum(
                    int(item["counts"]["chunks"]) for item in deleted
                ),
            },
        }
