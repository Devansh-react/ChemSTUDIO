"""Persistence helpers for versioned PostgreSQL/pgvector indexes."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Sequence
from uuid import UUID

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.database import Database
from database.models import (
    Document,
    DocumentChunk,
    DocumentEmbedding,
    DocumentPage,
    IndexManifest,
    IndexManifestChunk,
)


class IndexStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Manifests
    # ------------------------------------------------------------------
    async def get_manifest(
        self,
        document_id: UUID,
        user_id: UUID,
        indexing_version: str,
    ) -> IndexManifest | None:
        async with self.db.session() as session:
            result = await session.execute(
                select(IndexManifest)
                .where(IndexManifest.document_id == document_id)
                .where(IndexManifest.user_id == user_id)
                .where(IndexManifest.indexing_version == indexing_version)
            )
            return result.scalar_one_or_none()

    async def get_manifest_by_fingerprint(
        self,
        document_id: UUID,
        user_id: UUID,
        fingerprint: str,
    ) -> IndexManifest | None:
        async with self.db.session() as session:
            result = await session.execute(
                select(IndexManifest)
                .where(IndexManifest.document_id == document_id)
                .where(IndexManifest.user_id == user_id)
                .where(IndexManifest.indexing_fingerprint == fingerprint)
                .order_by(IndexManifest.created_at.desc())
                .limit(1)
            )
            return result.scalar_one_or_none()

    async def list_manifest_versions(
        self, document_id: UUID, user_id: UUID
    ) -> list[str]:
        async with self.db.session() as session:
            result = await session.execute(
                select(IndexManifest.indexing_version)
                .where(IndexManifest.document_id == document_id)
                .where(IndexManifest.user_id == user_id)
            )
            return [row for row in result.scalars().all() if row]

    async def upsert_manifest(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        indexing_fingerprint: str,
        expected_chunk_count: int,
        embedding_model: str,
        embedding_model_revision: str,
        embedding_dimension: int,
        configuration: dict[str, Any],
        status: str = "pending",
        expected_chunks: Sequence[dict[str, Any]] | None = None,
    ) -> IndexManifest:
        async with self.db.session() as session:
            result = await session.execute(
                select(IndexManifest)
                .where(IndexManifest.document_id == document_id)
                .where(IndexManifest.user_id == user_id)
                .where(IndexManifest.indexing_version == indexing_version)
            )
            manifest = result.scalar_one_or_none()
            if manifest is None:
                manifest = IndexManifest(
                    user_id=user_id,
                    document_id=document_id,
                    indexing_version=indexing_version,
                    indexing_fingerprint=indexing_fingerprint,
                    expected_chunk_count=expected_chunk_count,
                    embedding_model=embedding_model,
                    embedding_model_revision=embedding_model_revision,
                    embedding_dimension=embedding_dimension,
                    configuration=configuration,
                    status=status,
                )
                session.add(manifest)
                await session.flush()
            else:
                manifest.indexing_fingerprint = indexing_fingerprint
                manifest.expected_chunk_count = expected_chunk_count
                manifest.embedding_model = embedding_model
                manifest.embedding_model_revision = embedding_model_revision
                manifest.embedding_dimension = embedding_dimension
                manifest.configuration = configuration
                manifest.status = status
                manifest.updated_at = datetime.utcnow()

            if expected_chunks is not None:
                await session.execute(
                    delete(IndexManifestChunk).where(
                        IndexManifestChunk.manifest_id == manifest.id
                    )
                )
                if expected_chunks:
                    await session.execute(
                        pg_insert(IndexManifestChunk).values(
                            [
                                {
                                    "manifest_id": manifest.id,
                                    "user_id": user_id,
                                    "document_id": document_id,
                                    "chunk_id": chunk["chunk_id"],
                                    "chunk_index": chunk["chunk_index"],
                                    "content_hash": chunk["content_hash"],
                                    "page_number": chunk["page_number"],
                                    "token_count": chunk.get("token_count") or 0,
                                }
                                for chunk in expected_chunks
                            ]
                        )
                    )

            await session.commit()
            await session.refresh(manifest)
            return manifest

    async def set_manifest_status(
        self,
        manifest_id: UUID,
        *,
        status: str,
        last_verified_at: datetime | None = None,
    ) -> None:
        async with self.db.session() as session:
            values: dict[str, Any] = {
                "status": status,
                "updated_at": datetime.utcnow(),
            }
            if last_verified_at is not None:
                values["last_verified_at"] = last_verified_at
            await session.execute(
                update(IndexManifest)
                .where(IndexManifest.id == manifest_id)
                .values(**values)
            )
            await session.commit()

    async def expected_chunks(self, manifest_id: UUID) -> list[IndexManifestChunk]:
        async with self.db.session() as session:
            result = await session.execute(
                select(IndexManifestChunk)
                .where(IndexManifestChunk.manifest_id == manifest_id)
                .order_by(IndexManifestChunk.chunk_index)
            )
            return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Pages and chunks
    # ------------------------------------------------------------------
    async def upsert_pages(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        pages: Sequence[dict[str, Any]],
    ) -> None:
        if not pages:
            return
        async with self.db.session() as session:
            await session.execute(
                pg_insert(DocumentPage)
                .values(
                    [
                        {
                            "user_id": user_id,
                            "document_id": document_id,
                            "page_number": page["page_number"],
                            "page_text": page["page_text"],
                            "content_hash": page["content_hash"],
                        }
                        for page in pages
                    ]
                )
                .on_conflict_do_update(
                    constraint="uq_document_pages_document_page",
                    set_={
                        "page_text": pg_insert(DocumentPage).excluded.page_text,
                        "content_hash": pg_insert(DocumentPage).excluded.content_hash,
                    },
                )
            )
            await session.commit()

    async def load_pages(
        self, document_id: UUID, user_id: UUID
    ) -> list[dict[str, Any]]:
        async with self.db.session() as session:
            result = await session.execute(
                select(DocumentPage)
                .where(DocumentPage.document_id == document_id)
                .where(DocumentPage.user_id == user_id)
                .order_by(DocumentPage.page_number)
            )
            return [
                {
                    "page_number": row.page_number,
                    "page_text": row.page_text,
                    "content_hash": row.content_hash,
                }
                for row in result.scalars().all()
            ]

    async def upsert_chunks(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        chunks: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not chunks:
            return []
        async with self.db.session() as session:
            statement = pg_insert(DocumentChunk).values(
                [
                    {
                        "user_id": user_id,
                        "document_id": document_id,
                        "chunk_id": chunk["chunk_id"],
                        "chunk_text": chunk["chunk_text"],
                        "page_number": chunk["page_number"],
                        "chunk_index": chunk["chunk_index"],
                        "section_heading": chunk.get("section_heading"),
                        "char_start": chunk.get("char_start"),
                        "char_end": chunk.get("char_end"),
                        "token_count": chunk.get("token_count"),
                        "content_hash": chunk["content_hash"],
                        "indexing_version": indexing_version,
                    }
                    for chunk in chunks
                ]
            )
            statement = statement.on_conflict_do_update(
                constraint="uq_chunks_document_version_index",
                set_={
                    "chunk_id": statement.excluded.chunk_id,
                    "chunk_text": statement.excluded.chunk_text,
                    "content_hash": statement.excluded.content_hash,
                    "token_count": statement.excluded.token_count,
                    "user_id": statement.excluded.user_id,
                },
            )
            await session.execute(statement)

            chunk_ids = [chunk["chunk_id"] for chunk in chunks]
            result = await session.execute(
                select(DocumentChunk)
                .where(DocumentChunk.document_id == document_id)
                .where(DocumentChunk.user_id == user_id)
                .where(DocumentChunk.indexing_version == indexing_version)
                .where(DocumentChunk.chunk_id.in_(chunk_ids))
                .order_by(DocumentChunk.chunk_index)
            )
            rows = [
                {
                    "chunk_id": row.chunk_id,
                    "chunk_text": row.chunk_text,
                    "chunk_index": row.chunk_index,
                    "page_number": row.page_number,
                    "content_hash": row.content_hash,
                }
                for row in result.scalars().all()
            ]
            await session.commit()
            return rows

    async def load_chunks(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        chunk_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        async with self.db.session() as session:
            statement = (
                select(DocumentChunk)
                .where(DocumentChunk.user_id == user_id)
                .where(DocumentChunk.document_id == document_id)
                .where(DocumentChunk.indexing_version == indexing_version)
                .order_by(DocumentChunk.chunk_index)
            )
            if chunk_ids is not None:
                statement = statement.where(DocumentChunk.chunk_id.in_(chunk_ids))
            result = await session.execute(statement)
            return [
                {
                    "chunk_id": row.chunk_id,
                    "chunk_text": row.chunk_text,
                    "chunk_index": row.chunk_index,
                    "page_number": row.page_number,
                    "content_hash": row.content_hash,
                }
                for row in result.scalars().all()
            ]

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------
    async def upsert_embeddings(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        embedding_model: str,
        embedding_model_revision: str,
        embeddings: Sequence[dict[str, Any]],
    ) -> None:
        if not embeddings:
            return
        async with self.db.session() as session:
            statement = pg_insert(DocumentEmbedding).values(
                [
                    {
                        "chunk_id": item["chunk_id"],
                        "document_id": document_id,
                        "user_id": user_id,
                        "embedding": item["embedding"],
                        "embedding_model": embedding_model,
                        "embedding_model_revision": embedding_model_revision,
                        "indexing_version": indexing_version,
                    }
                    for item in embeddings
                ]
            )
            statement = statement.on_conflict_do_update(
                constraint="uq_embeddings_chunk_id",
                set_={
                    "embedding": statement.excluded.embedding,
                    "embedding_model": statement.excluded.embedding_model,
                    "embedding_model_revision": statement.excluded.embedding_model_revision,
                    "indexing_version": statement.excluded.indexing_version,
                    "user_id": statement.excluded.user_id,
                    "document_id": statement.excluded.document_id,
                },
            )
            await session.execute(statement)
            await session.commit()

    async def existing_embeddings(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        chunk_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        if not chunk_ids:
            return {}
        async with self.db.session() as session:
            result = await session.execute(
                select(DocumentEmbedding)
                .where(DocumentEmbedding.user_id == user_id)
                .where(DocumentEmbedding.document_id == document_id)
                .where(DocumentEmbedding.indexing_version == indexing_version)
                .where(DocumentEmbedding.chunk_id.in_(chunk_ids))
            )
            return {
                row.chunk_id: {
                    "embedding_model": row.embedding_model,
                    "embedding_model_revision": row.embedding_model_revision,
                    "indexing_version": row.indexing_version,
                }
                for row in result.scalars().all()
            }

    async def embedding_counts(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
    ) -> dict[str, int]:
        async with self.db.session() as session:
            chunk_count = await session.scalar(
                select(func.count())
                .select_from(DocumentChunk)
                .where(DocumentChunk.user_id == user_id)
                .where(DocumentChunk.document_id == document_id)
                .where(DocumentChunk.indexing_version == indexing_version)
            )
            embedding_count = await session.scalar(
                select(func.count())
                .select_from(DocumentEmbedding)
                .where(DocumentEmbedding.user_id == user_id)
                .where(DocumentEmbedding.document_id == document_id)
                .where(DocumentEmbedding.indexing_version == indexing_version)
            )
            return {
                "chunks": int(chunk_count or 0),
                "embeddings": int(embedding_count or 0),
            }

    async def delete_embeddings(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str | None = None,
    ) -> int:
        async with self.db.session() as session:
            statement = (
                delete(DocumentEmbedding)
                .where(DocumentEmbedding.user_id == user_id)
                .where(DocumentEmbedding.document_id == document_id)
            )
            if indexing_version:
                statement = statement.where(
                    DocumentEmbedding.indexing_version == indexing_version
                )
            result = await session.execute(statement)
            await session.commit()
            return int(result.rowcount or 0)

    # ------------------------------------------------------------------
    # Verification and activation
    # ------------------------------------------------------------------
    async def verify_index(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        fingerprint: str,
        manifest_id: UUID,
        expected: Sequence[dict[str, Any]],
        embedding_model: str,
        embedding_model_revision: str,
        embedding_dimension: int,
    ) -> dict[str, Any]:
        expected_by_id = {item["chunk_id"]: item for item in expected}
        existing = await self.existing_embeddings(
            user_id=user_id,
            document_id=document_id,
            indexing_version=indexing_version,
            chunk_ids=list(expected_by_id),
        )
        missing = [
            chunk_id for chunk_id in expected_by_id if chunk_id not in existing
        ]
        metadata_mismatch = [
            chunk_id
            for chunk_id, record in existing.items()
            if record["embedding_model"] != embedding_model
            or record["embedding_model_revision"] != embedding_model_revision
            or record["indexing_version"] != indexing_version
        ]
        counts = await self.embedding_counts(
            user_id=user_id,
            document_id=document_id,
            indexing_version=indexing_version,
        )
        manifest = await self.get_manifest(document_id, user_id, indexing_version)
        manifest_ok = bool(
            manifest
            and manifest.id == manifest_id
            and manifest.indexing_fingerprint == fingerprint
            and manifest.expected_chunk_count == len(expected)
            and manifest.embedding_dimension == embedding_dimension
        )
        complete = (
            manifest_ok
            and not missing
            and not metadata_mismatch
            and counts["chunks"] == len(expected)
            and counts["embeddings"] == len(expected)
        )
        return {
            "complete": complete,
            "manifest_ok": manifest_ok,
            "missing_chunk_ids": missing,
            "metadata_mismatch_chunk_ids": metadata_mismatch,
            "counts": counts,
            "expected_count": len(expected),
        }

    async def activate_document_index(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
        fingerprint: str,
        chunk_count: int,
        embedding_model: str,
        embedding_model_revision: str,
        embedding_dimension: int,
        total_pages: int | None,
        manifest_id: UUID,
    ) -> None:
        """Atomically switch the document to a fully verified index version."""
        async with self.db.session() as session:
            await session.execute(
                update(Document)
                .where(Document.id == document_id)
                .where(Document.user_id == user_id)
                .values(
                    indexing_version=indexing_version,
                    indexing_fingerprint=fingerprint,
                    indexing_status="indexed",
                    ingestion_status="completed",
                    ingestion_error=None,
                    chunk_count=chunk_count,
                    total_pages=total_pages,
                    embedding_model=embedding_model,
                    embedding_model_revision=embedding_model_revision,
                    embedding_dimension=embedding_dimension,
                    # PostgreSQL full-text search is generated directly from
                    # chunk text, so no separate BM25 write is required.
                    bm25_indexed=True,
                    updated_at=datetime.utcnow(),
                )
            )
            await session.execute(
                update(IndexManifest)
                .where(IndexManifest.id == manifest_id)
                .values(
                    status="complete",
                    last_verified_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
            )
            await session.commit()

    async def delete_index_version(
        self,
        *,
        user_id: UUID,
        document_id: UUID,
        indexing_version: str,
    ) -> dict[str, int]:
        async with self.db.session() as session:
            embeddings = await session.execute(
                delete(DocumentEmbedding)
                .where(DocumentEmbedding.user_id == user_id)
                .where(DocumentEmbedding.document_id == document_id)
                .where(DocumentEmbedding.indexing_version == indexing_version)
            )
            chunks = await session.execute(
                delete(DocumentChunk)
                .where(DocumentChunk.user_id == user_id)
                .where(DocumentChunk.document_id == document_id)
                .where(DocumentChunk.indexing_version == indexing_version)
            )
            manifests = await session.execute(
                delete(IndexManifest)
                .where(IndexManifest.user_id == user_id)
                .where(IndexManifest.document_id == document_id)
                .where(IndexManifest.indexing_version == indexing_version)
            )
            await session.commit()
            return {
                "embeddings": int(embeddings.rowcount or 0),
                "chunks": int(chunks.rowcount or 0),
                "manifests": int(manifests.rowcount or 0),
            }

    async def delete_document_index_data(
        self, *, user_id: UUID, document_id: UUID
    ) -> dict[str, int]:
        async with self.db.session() as session:
            embeddings = await session.execute(
                delete(DocumentEmbedding)
                .where(DocumentEmbedding.user_id == user_id)
                .where(DocumentEmbedding.document_id == document_id)
            )
            chunks = await session.execute(
                delete(DocumentChunk)
                .where(DocumentChunk.user_id == user_id)
                .where(DocumentChunk.document_id == document_id)
            )
            pages = await session.execute(
                delete(DocumentPage)
                .where(DocumentPage.user_id == user_id)
                .where(DocumentPage.document_id == document_id)
            )
            manifests = await session.execute(
                delete(IndexManifest)
                .where(IndexManifest.user_id == user_id)
                .where(IndexManifest.document_id == document_id)
            )
            await session.commit()
            return {
                "embeddings": int(embeddings.rowcount or 0),
                "chunks": int(chunks.rowcount or 0),
                "pages": int(pages.rowcount or 0),
                "manifests": int(manifests.rowcount or 0),
            }

    async def document_index_counts(
        self, *, user_id: UUID, document_id: UUID
    ) -> dict[str, int]:
        async with self.db.session() as session:
            values = {}
            for name, model in (
                ("embeddings", DocumentEmbedding),
                ("chunks", DocumentChunk),
                ("pages", DocumentPage),
                ("manifests", IndexManifest),
            ):
                values[name] = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(model)
                        .where(model.user_id == user_id)
                        .where(model.document_id == document_id)
                    )
                    or 0
                )
            return values

    async def find_orphans(
        self, *, limit: int = 500, offset: int = 0
    ) -> dict[str, list[dict[str, Any]]]:
        """Return paginated, read-only orphan diagnostics.

        This never extracts a PDF or generates an embedding. The SQL checks
        only relational identifiers and ownership consistency.
        """
        async with self.db.session() as session:
            embedding_orphans = await session.execute(
                text(
                    """
                    SELECT e.id, e.user_id, e.document_id, e.chunk_id
                    FROM document_embeddings e
                    LEFT JOIN document_chunks c
                      ON c.chunk_id = e.chunk_id
                     AND c.user_id = e.user_id
                     AND c.document_id = e.document_id
                    WHERE c.id IS NULL
                    ORDER BY e.id
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"limit": limit, "offset": offset},
            )
            chunk_orphans = await session.execute(
                text(
                    """
                    SELECT c.id, c.user_id, c.document_id, c.chunk_id
                    FROM document_chunks c
                    LEFT JOIN documents d
                      ON d.id = c.document_id AND d.user_id = c.user_id
                    WHERE d.id IS NULL
                    ORDER BY c.id
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"limit": limit, "offset": offset},
            )
            ownership_mismatches = await session.execute(
                text(
                    """
                    SELECT c.id, c.user_id, c.document_id, c.chunk_id
                    FROM document_chunks c
                    JOIN documents d ON d.id = c.document_id
                    WHERE c.user_id <> d.user_id
                    ORDER BY c.id
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"limit": limit, "offset": offset},
            )
            deleted_embeddings = await session.execute(
                text(
                    """
                    SELECT e.id, e.user_id, e.document_id, e.chunk_id
                    FROM document_embeddings e
                    JOIN documents d ON d.id = e.document_id
                    WHERE d.deleted_at IS NOT NULL
                    ORDER BY e.id
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"limit": limit, "offset": offset},
            )
            incomplete_documents = await session.execute(
                text(
                    """
                    SELECT d.id, d.user_id, d.indexing_version, d.chunk_count,
                           count(e.id) AS embedding_count
                    FROM documents d
                    LEFT JOIN document_embeddings e
                      ON e.document_id = d.id
                     AND e.user_id = d.user_id
                     AND e.indexing_version = d.indexing_version
                    WHERE d.deleted_at IS NULL
                      AND d.ingestion_status = 'completed'
                    GROUP BY d.id
                    HAVING count(e.id) <> d.chunk_count
                    ORDER BY d.id
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"limit": limit, "offset": offset},
            )
            stale_jobs = await session.execute(
                text(
                    """
                    SELECT j.id, j.user_id, j.document_id, j.status, j.attempts
                    FROM cleanup_jobs j
                    WHERE j.status IN ('pending','failed')
                      AND COALESCE(j.next_attempt_at, j.scheduled_at)
                          < now() - interval '1 hour'
                    ORDER BY j.id
                    LIMIT :limit OFFSET :offset
                    """
                ),
                {"limit": limit, "offset": offset},
            )
        return {
            "embeddings_without_chunk": [dict(row._mapping) for row in embedding_orphans],
            "chunks_without_document": [dict(row._mapping) for row in chunk_orphans],
            "ownership_mismatches": [dict(row._mapping) for row in ownership_mismatches],
            "embeddings_for_deleted_documents": [
                dict(row._mapping) for row in deleted_embeddings
            ],
            "completed_documents_missing_index": [
                dict(row._mapping) for row in incomplete_documents
            ],
            "stale_cleanup_jobs": [dict(row._mapping) for row in stale_jobs],
        }


from sqlalchemy import text  # noqa: E402  (used by orphan diagnostics)
