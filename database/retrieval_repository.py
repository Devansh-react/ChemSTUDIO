"""User-scoped pgvector and PostgreSQL full-text retrieval.

All filters are applied in SQL. There is no post-filtering of global vector
results, so another user's chunks can never be ranked and then discarded.

The public synchronous functions use a synchronous SQLAlchemy engine because
the retriever agent runs inside a worker thread. Using ``asyncio.run`` with a
shared async engine from arbitrary caller threads is unsafe: the engine binds
connections to the first event loop it sees. Async wrappers are provided for
async callers and delegate to the sync implementation via a thread.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import Engine

from Config.settings import get_settings
from services.embedding_service import get_embedding_service
from services.indexing_config import tokenize
from utils.metrics import metrics


logger = logging.getLogger(__name__)


_engine: Engine | None = None
_engine_url: str | None = None


def _get_engine() -> Engine:
    global _engine, _engine_url

    url = get_settings().database_url
    if _engine is None or _engine_url != url:
        if _engine is not None:
            _engine.dispose()
        _engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)
        _engine_url = url
    return _engine


def _fts_query(query: str) -> str:
    """Build OR semantics for user queries.

    ``websearch_to_tsquery`` treats whitespace as AND, which is too strict for
    natural-language literature questions (e.g. "polar solvent DMF" would
    require every token in one chunk). Quoting each token and joining with OR
    keeps the query safe while allowing partial matches.
    """
    seen: list[str] = []
    for token in tokenize(query):
        if token not in seen:
            seen.append(token)
    if not seen:
        return ""
    return " OR ".join(f'"{token}"' for token in seen)


def _document_scope_sql(document_ids: Sequence[str] | None) -> str:
    if document_ids:
        return " AND d.id = ANY(:document_ids)"
    return ""


def _normalise_document_ids(document_ids: Sequence[str] | None) -> list[UUID]:
    if not document_ids:
        return []
    values: list[UUID] = []
    for raw in document_ids:
        try:
            values.append(UUID(str(raw)))
        except (TypeError, ValueError):
            # Never pass checksums or arbitrary strings into the UUID scope.
            continue
    return values


def _row_to_candidate(row, *, engine: str) -> dict[str, Any]:
    metadata = {
        "document_id": row.checksum_sha256,
        "db_document_id": str(row.document_id),
        "pdf_name": row.filename,
        "page": max(0, int(row.page_number) - 1),
        "page_number": int(row.page_number),
        "chunk_index": int(row.chunk_index),
        "section_heading": row.section_heading,
        "content_hash": row.content_hash,
        "chunk_id": row.chunk_id,
        "indexing_version": row.indexing_version,
    }
    candidate: dict[str, Any] = {
        "chunk_id": row.chunk_id,
        "content": row.chunk_text,
        "metadata": metadata,
    }
    if engine == "dense":
        candidate["dense_distance"] = float(row.score)
    else:
        candidate["bm25_score"] = float(row.score)
    return candidate


def _execute_search_rows(
    *, engine_name: str, statement, params: dict[str, Any]
):
    """Execute one retrieval query and record latency/outcome metrics."""
    started = time.perf_counter()
    labels = {"engine": engine_name}
    try:
        with _get_engine().connect() as connection:
            rows = connection.execute(statement, params).all()
    except Exception:
        metrics.increment("retrieval.errors", labels=labels)
        metrics.observe(
            "retrieval.latency_seconds",
            time.perf_counter() - started,
            labels={**labels, "outcome": "error"},
        )
        logger.exception(
            "retrieval_query_failed",
            extra={"retrieval_engine": engine_name},
        )
        raise
    elapsed = time.perf_counter() - started
    metrics.increment("retrieval.queries", labels=labels)
    metrics.increment("retrieval.candidates", len(rows), labels=labels)
    metrics.observe(
        "retrieval.latency_seconds", elapsed, labels={**labels, "outcome": "ok"}
    )
    logger.info(
        "retrieval_query_completed",
        extra={
            "retrieval_engine": engine_name,
            "result_count": len(rows),
            "duration_ms": round(elapsed * 1000, 2),
        },
    )
    return rows


def dense_search(
    *,
    user_id: str | UUID,
    document_ids: Sequence[str] | None,
    query: str,
    k: int,
) -> list[dict[str, Any]]:
    """Return nearest embeddings for one authenticated user only."""
    if not query.strip() or k <= 0:
        return []

    scoped_ids = _normalise_document_ids(document_ids)
    if document_ids and not scoped_ids:
        return []

    settings = get_settings()
    query_vector = get_embedding_service().embed_query(query)
    sql = text(
        f"""
        SELECT
            e.chunk_id,
            c.chunk_text,
            c.chunk_index,
            c.page_number,
            c.section_heading,
            c.content_hash,
            c.indexing_version,
            d.id AS document_id,
            d.filename,
            d.checksum_sha256,
            e.embedding <=> CAST(:query_vector AS vector) AS score
        FROM document_embeddings e
        JOIN document_chunks c
          ON c.chunk_id = e.chunk_id
         AND c.user_id = e.user_id
         AND c.document_id = e.document_id
         AND c.indexing_version = e.indexing_version
        JOIN documents d
          ON d.id = e.document_id
         AND d.user_id = e.user_id
        WHERE e.user_id = :user_id
          AND d.user_id = :user_id
          AND d.deleted_at IS NULL
          AND d.deletion_status = 'active'
          AND d.ingestion_status = 'completed'
          AND d.indexing_status = 'indexed'
          AND d.indexing_version IS NOT NULL
          AND e.indexing_version = d.indexing_version
          AND c.indexing_version = d.indexing_version
          AND e.embedding_model = :embedding_model
          AND e.embedding_model_revision = :embedding_model_revision
          {_document_scope_sql(document_ids)}
        ORDER BY e.embedding <=> CAST(:query_vector AS vector)
        LIMIT :limit
        """
    )
    if document_ids:
        sql = sql.bindparams(bindparam("document_ids", expanding=False))
    params: dict[str, Any] = {
        "user_id": UUID(str(user_id)),
        "query_vector": str(query_vector),
        "embedding_model": settings.embedding_model,
        "embedding_model_revision": settings.embedding_model_revision,
        "limit": int(k),
    }
    if document_ids:
        params["document_ids"] = scoped_ids

    rows = _execute_search_rows(
        engine_name="dense", statement=sql, params=params
    )

    return [
        {**_row_to_candidate(row, engine="dense"), "rank": rank}
        for rank, row in enumerate(rows, start=1)
    ]


def sparse_search(
    *,
    user_id: str | UUID,
    document_ids: Sequence[str] | None,
    query: str,
    k: int,
) -> list[dict[str, Any]]:
    """PostgreSQL full-text search scoped to one user and authorized docs."""
    if not query.strip() or k <= 0:
        return []

    scoped_ids = _normalise_document_ids(document_ids)
    if document_ids and not scoped_ids:
        return []

    ts_query = _fts_query(query)
    if not ts_query:
        return []

    sql = text(
        f"""
        SELECT
            c.chunk_id,
            c.chunk_text,
            c.chunk_index,
            c.page_number,
            c.section_heading,
            c.content_hash,
            c.indexing_version,
            d.id AS document_id,
            d.filename,
            d.checksum_sha256,
            ts_rank_cd(
                to_tsvector('simple', c.chunk_text),
                websearch_to_tsquery('simple', :ts_query)
            ) AS score
        FROM document_chunks c
        JOIN documents d
          ON d.id = c.document_id
         AND d.user_id = c.user_id
        WHERE c.user_id = :user_id
          AND d.user_id = :user_id
          AND d.deleted_at IS NULL
          AND d.deletion_status = 'active'
          AND d.ingestion_status = 'completed'
          AND d.indexing_status = 'indexed'
          AND d.indexing_version IS NOT NULL
          AND c.indexing_version = d.indexing_version
          AND to_tsvector('simple', c.chunk_text)
              @@ websearch_to_tsquery('simple', :ts_query)
          {_document_scope_sql(document_ids)}
        ORDER BY score DESC
        LIMIT :limit
        """
    )
    if document_ids:
        sql = sql.bindparams(bindparam("document_ids", expanding=False))
    params: dict[str, Any] = {
        "user_id": UUID(str(user_id)),
        "ts_query": ts_query,
        "limit": int(k),
    }
    if document_ids:
        params["document_ids"] = scoped_ids

    rows = _execute_search_rows(
        engine_name="sparse", statement=sql, params=params
    )

    return [
        {**_row_to_candidate(row, engine="sparse"), "rank": rank}
        for rank, row in enumerate(rows, start=1)
    ]


async def async_dense_search(
    *,
    user_id: str | UUID,
    document_ids: Sequence[str] | None,
    query: str,
    k: int,
) -> list[dict[str, Any]]:
    return await asyncio.to_thread(
        dense_search,
        user_id=user_id,
        document_ids=document_ids,
        query=query,
        k=k,
    )


async def async_sparse_search(
    *,
    user_id: str | UUID,
    document_ids: Sequence[str] | None,
    query: str,
    k: int,
) -> list[dict[str, Any]]:
    return await asyncio.to_thread(
        sparse_search,
        user_id=user_id,
        document_ids=document_ids,
        query=query,
        k=k,
    )
