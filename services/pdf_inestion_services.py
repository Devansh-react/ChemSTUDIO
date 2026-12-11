"""User-scoped, versioned PDF ingestion backed by PostgreSQL + pgvector."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from langchain_core.documents import Document as LangChainDocument

from Config.settings import get_settings
from database.database import get_database
from database.index_store import IndexStore
from database.service import DatabaseService
from services.embedding_service import get_embedding_service
from services.indexing_config import (
    build_deterministic_chunk_id,
    chunk_content_hash,
    count_tokens,
    indexing_configuration,
    indexing_fingerprint,
    next_indexing_version,
    normalise_text,
)
from tools.retrieval.RAG_tool import ingest_pdf
from tools.retrieval.text_splitter import split_documents
from utils.schema import ReactionState


logger = logging.getLogger(__name__)

# Use the configured shared database; tests override this service directly.
db = get_database()
db_service = DatabaseService(db)

EMBED_BATCH_SIZE = 64


def compute_sha256(filepath: str) -> str:
    """Compute SHA256 checksum of file."""
    sha256_hash = hashlib.sha256()
    with open(filepath, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()


def _upload_root() -> Path:
    settings = get_settings()
    configured = os.getenv(
        "CHEMSTUDIO_UPLOAD_DIRECTORY", settings.upload_directory
    )
    return Path(configured).expanduser().resolve()


def _user_directory(user_id: UUID) -> Path:
    root = _upload_root()
    user_directory = (root / str(user_id)).resolve()
    try:
        user_directory.relative_to(root)
    except ValueError as error:
        raise ValueError("Invalid user storage directory") from error
    user_directory.mkdir(parents=True, exist_ok=True)
    return user_directory


def _relative_storage_key(path: Path) -> str:
    root = _upload_root()
    resolved = path.expanduser().resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError as error:
        raise ValueError("Storage path escapes the upload root") from error
    return relative.as_posix()


def ensure_user_owned_file(
    pdf_path: str | Path,
    user_id: UUID,
    *,
    filename: str | None = None,
) -> tuple[Path, str, int]:
    """Copy an external/legacy PDF into the authenticated user's directory.

    Returns ``(absolute_path, relative_object_key, size_bytes)``. Client input
    is never used as the storage path; only the basename is retained for the
    display filename.
    """
    source = Path(pdf_path).expanduser().resolve()
    if not source.exists() or not source.is_file():
        raise FileNotFoundError(f"PDF file was not found: {source.name}")
    if source.suffix.lower() != ".pdf":
        raise ValueError("Only PDF files are supported")

    user_directory = _user_directory(user_id)
    try:
        source.relative_to(user_directory)
        relative = source.relative_to(_upload_root())
        return source, relative.as_posix(), source.stat().st_size
    except ValueError:
        pass

    safe_name = Path(filename or source.name).name
    destination = user_directory / f"{uuid4().hex}.pdf"
    shutil.copyfile(source, destination)
    return destination, _relative_storage_key(destination), destination.stat().st_size


def resolve_storage_path(user_id: UUID, object_key: str) -> Path:
    """Resolve a stored relative key and reject traversal/symlink escapes."""
    root = _upload_root()
    candidate = (root / object_key).resolve()
    user_directory = (root / str(user_id)).resolve()
    try:
        candidate.relative_to(user_directory)
    except ValueError as error:
        raise ValueError("Stored document path is outside the user directory") from error
    return candidate


async def _extract_or_reuse_pages(
    *,
    store: IndexStore,
    document_id: UUID,
    user_id: UUID,
    pdf_path: str,
    allow_reuse: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Use stored page text when extraction/chunking inputs are compatible."""
    pages: list[dict[str, Any]] = []
    if allow_reuse:
        pages = await store.load_pages(document_id, user_id)

    if pages:
        page_documents = [
            LangChainDocument(
                page_content=page["page_text"],
                metadata={
                    "source": f"{document_id}.pdf",
                    "pdf_name": f"{document_id}.pdf",
                    "page": int(page["page_number"]) - 1,
                    "total_pages": len(pages),
                },
            )
            for page in pages
        ]
        chunks = split_documents(page_documents)
        return (
            {
                "document_id": "",
                "pdf_name": f"{document_id}.pdf",
                "total_pages": len(pages),
                "chunks_created": len(chunks),
                "chunks": chunks,
                "pages": [],
                "reused_pages": True,
            },
            pages,
        )

    result = ingest_pdf(pdf_path)
    extracted_pages = []
    for page in result.get("pages") or []:
        page_number = int(page.metadata.get("page", 0)) + 1
        text = normalise_text(page.page_content)
        extracted_pages.append(
            {
                "page_number": page_number,
                "page_text": text,
                "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            }
        )
    return result, extracted_pages


def _prepare_chunks(
    chunks: list[Any],
    *,
    user_id: UUID,
    document_id: UUID,
    indexing_version: str,
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for fallback_index, chunk in enumerate(chunks):
        metadata = getattr(chunk, "metadata", {}) or {}
        page_content = getattr(chunk, "page_content", None)
        if page_content is None:
            page_content = metadata.get("chunk_text") or metadata.get("text") or ""
        text = normalise_text(str(page_content))
        content_hash = chunk_content_hash(text)
        chunk_index = int(metadata.get("chunk_index", fallback_index))
        chunk_id = build_deterministic_chunk_id(
            user_id=str(user_id),
            document_id=str(document_id),
            indexing_version=indexing_version,
            chunk_index=chunk_index,
            content_hash=content_hash,
        )
        # Metadata pages are 0-based; PostgreSQL stores 1-based page numbers.
        page_number = int(metadata.get("page", 0)) + 1
        prepared.append(
            {
                "chunk_id": chunk_id,
                "chunk_text": text,
                "page_number": max(1, page_number),
                "chunk_index": max(0, chunk_index),
                "section_heading": metadata.get("section_heading"),
                "char_start": metadata.get("char_start"),
                "char_end": metadata.get("char_end"),
                "content_hash": content_hash,
                "token_count": count_tokens(text),
            }
        )
    prepared.sort(key=lambda item: item["chunk_index"])
    return prepared


def _manifest_configuration() -> dict[str, Any]:
    return dict(indexing_configuration())


async def _embed_missing(
    *,
    store: IndexStore,
    user_id: UUID,
    document_id: UUID,
    indexing_version: str,
    chunks: list[dict[str, Any]],
) -> int:
    embeddings = get_embedding_service()
    if not chunks:
        return 0

    identity = embeddings.identity()
    generated = 0
    for start in range(0, len(chunks), EMBED_BATCH_SIZE):
        batch = chunks[start : start + EMBED_BATCH_SIZE]
        vectors = embeddings.embed_documents(
            [item["chunk_text"] for item in batch]
        )
        await store.upsert_embeddings(
            user_id=user_id,
            document_id=document_id,
            indexing_version=indexing_version,
            embedding_model=str(identity["embedding_model"]),
            embedding_model_revision=str(identity["embedding_model_revision"]),
            embeddings=[
                {"chunk_id": item["chunk_id"], "embedding": vector}
                for item, vector in zip(batch, vectors)
            ],
        )
        generated += len(batch)
    return generated


async def _repair_existing_index(
    *,
    store: IndexStore,
    document,
    user_id: UUID,
    fingerprint: str,
    config: dict[str, Any],
) -> dict[str, Any] | None:
    """Repair only missing embeddings for an otherwise compatible manifest."""
    if not document.indexing_version:
        return None
    manifest = await store.get_manifest(
        document.id, user_id, document.indexing_version
    )
    if manifest is None or manifest.indexing_fingerprint != fingerprint:
        return None

    expected = await store.expected_chunks(manifest.id)
    if not expected:
        return None
    expected_payload = [
        {
            "chunk_id": row.chunk_id,
            "chunk_index": row.chunk_index,
            "content_hash": row.content_hash,
            "page_number": row.page_number,
            "token_count": row.token_count,
        }
        for row in expected
    ]
    identity = get_embedding_service().identity()
    verification = await store.verify_index(
        user_id=user_id,
        document_id=document.id,
        indexing_version=document.indexing_version,
        fingerprint=fingerprint,
        manifest_id=manifest.id,
        expected=expected_payload,
        embedding_model=str(identity["embedding_model"]),
        embedding_model_revision=str(identity["embedding_model_revision"]),
        embedding_dimension=int(config["embedding_dimension"]),
    )
    if verification["complete"]:
        return {
            "reused": True,
            "repaired": False,
            "indexing_version": document.indexing_version,
            "chunks_created": verification["expected_count"],
        }

    missing_ids = verification["missing_chunk_ids"]
    if not missing_ids:
        # Metadata inconsistency requires a staged rebuild, not an embedding
        # patch. Do not mark the document completed in this state.
        return None

    stored_chunks = await store.load_chunks(
        user_id=user_id,
        document_id=document.id,
        indexing_version=document.indexing_version,
        chunk_ids=missing_ids,
    )
    if len(stored_chunks) != len(missing_ids):
        return None

    await _embed_missing(
        store=store,
        user_id=user_id,
        document_id=document.id,
        indexing_version=document.indexing_version,
        chunks=stored_chunks,
    )
    verification = await store.verify_index(
        user_id=user_id,
        document_id=document.id,
        indexing_version=document.indexing_version,
        fingerprint=fingerprint,
        manifest_id=manifest.id,
        expected=expected_payload,
        embedding_model=str(identity["embedding_model"]),
        embedding_model_revision=str(identity["embedding_model_revision"]),
        embedding_dimension=int(config["embedding_dimension"]),
    )
    if not verification["complete"]:
        return None

    await store.activate_document_index(
        user_id=user_id,
        document_id=document.id,
        indexing_version=document.indexing_version,
        fingerprint=fingerprint,
        chunk_count=verification["expected_count"],
        embedding_model=str(identity["embedding_model"]),
        embedding_model_revision=str(identity["embedding_model_revision"]),
        embedding_dimension=int(config["embedding_dimension"]),
        total_pages=document.total_pages,
        manifest_id=manifest.id,
    )
    return {
        "reused": True,
        "repaired": True,
        "indexing_version": document.indexing_version,
        "chunks_created": verification["expected_count"],
    }


def _default_db_service() -> DatabaseService:
    """Return the module-level service (tests monkeypatch the global)."""
    return globals()["db_service"]


async def _ingest_one(
    pdf_path: str,
    user_uuid: UUID,
    service: DatabaseService | None = None,
) -> dict[str, Any]:
    db_service = service or _default_db_service()
    checksum = compute_sha256(pdf_path)
    filename = Path(pdf_path).name
    settings = get_settings()
    config = _manifest_configuration()
    fingerprint = indexing_fingerprint()
    embeddings = get_embedding_service()
    identity = embeddings.identity()
    store = IndexStore(db_service.db)

    existing = await db_service.get_document_by_checksum(user_uuid, checksum)
    if existing is not None and existing.deletion_status != "active":
        raise ValueError("Document is being deleted and cannot be re-ingested.")

    # Fast path: a healthy, compatible index is reused without PDF extraction.
    if existing is not None:
        repaired = await _repair_existing_index(
            store=store,
            document=existing,
            user_id=user_uuid,
            fingerprint=fingerprint,
            config=config,
        )
        if repaired is not None:
            return {
                **repaired,
                "document": existing,
                "db_document_id": str(existing.id),
                "checksum": checksum,
                "pdf_name": existing.filename,
                "total_pages": existing.total_pages,
            }

    # Ensure the physical file is inside this user's namespace before writing
    # any database record.
    storage_path, object_key, file_size = ensure_user_owned_file(
        pdf_path, user_uuid, filename=filename
    )

    document = existing
    extraction_path = storage_path
    if document is None:
        document = await db_service.create_document(
            user_id=user_uuid,
            filename=filename,
            object_key=object_key,
            file_size_bytes=file_size,
            checksum_sha256=checksum,
            mime_type="application/pdf",
        )
    else:
        stored_path = resolve_storage_path(user_uuid, document.object_key)
        if not stored_path.exists():
            await db_service.update_document_storage(
                document.id, user_uuid, object_key, file_size
            )
            document = await db_service.get_document_for_user(
                document.id, user_uuid
            )
            extraction_path = storage_path
        else:
            # The existing file has the same checksum. Extract from it and
            # discard a redundant newly uploaded copy.
            extraction_path = stored_path
            if storage_path != stored_path and storage_path.exists():
                storage_path.unlink(missing_ok=True)

    if document is None:
        raise LookupError("Document record could not be created")

    # A staged rebuild must not take the currently active index offline. Keep
    # document-level indexing state pointing at the old version until the new
    # manifest is verified and atomically activated.
    active_index = bool(
        existing is not None
        and existing.indexing_status == "indexed"
        and existing.indexing_version
    )
    staging_values: dict[str, object] = {}
    if not active_index:
        staging_values = {
            "indexing_fingerprint": fingerprint,
            "embedding_model": str(identity["embedding_model"]),
            "embedding_model_revision": str(identity["embedding_model_revision"]),
            "embedding_dimension": int(identity["embedding_dimension"]),
        }
    await db_service.update_document_ingestion(
        document.id,
        "completed" if active_index else "processing",
        user_id=user_uuid,
        indexing_status="indexed" if active_index else "indexing",
        **staging_values,
    )

    # Choose a new version. A compatible manifest was already handled above,
    # so this is either the first index or a staged rebuild.
    versions = await store.list_manifest_versions(document.id, user_uuid)
    indexing_version = next_indexing_version(versions)

    previous_manifest = None
    if versions:
        # The newest manifest describes what was previously extracted.
        for version in sorted(
            versions, key=lambda value: int(value.lstrip("v") or 0), reverse=True
        ):
            previous_manifest = await store.get_manifest(
                document.id, user_uuid, version
            )
            if previous_manifest is not None:
                break

    parser_compatible = bool(
        previous_manifest
        and previous_manifest.configuration.get("parser")
        == config.get("parser")
        and previous_manifest.configuration.get("parser_version")
        == config.get("parser_version")
        and previous_manifest.configuration.get("preprocessing_version")
        == config.get("preprocessing_version")
    )

    result, pages = await _extract_or_reuse_pages(
        store=store,
        document_id=document.id,
        user_id=user_uuid,
        pdf_path=str(extraction_path),
        allow_reuse=parser_compatible,
    )

    prepared_chunks = _prepare_chunks(
        list(result.get("chunks") or []),
        user_id=user_uuid,
        document_id=document.id,
        indexing_version=indexing_version,
    )
    if not prepared_chunks:
        raise ValueError("No searchable chunks were created from the PDF.")

    if pages:
        await store.upsert_pages(
            user_id=user_uuid,
            document_id=document.id,
            pages=pages,
        )

    manifest = await store.upsert_manifest(
        user_id=user_uuid,
        document_id=document.id,
        indexing_version=indexing_version,
        indexing_fingerprint=fingerprint,
        expected_chunk_count=len(prepared_chunks),
        embedding_model=str(identity["embedding_model"]),
        embedding_model_revision=str(identity["embedding_model_revision"]),
        embedding_dimension=int(identity["embedding_dimension"]),
        configuration=config,
        status="indexing",
        expected_chunks=prepared_chunks,
    )

    stored_chunks = await store.upsert_chunks(
        user_id=user_uuid,
        document_id=document.id,
        indexing_version=indexing_version,
        chunks=prepared_chunks,
    )

    await _embed_missing(
        store=store,
        user_id=user_uuid,
        document_id=document.id,
        indexing_version=indexing_version,
        chunks=stored_chunks,
    )

    expected_payload = [
        {
            "chunk_id": item["chunk_id"],
            "chunk_index": item["chunk_index"],
            "content_hash": item["content_hash"],
            "page_number": item["page_number"],
            "token_count": item["token_count"],
        }
        for item in prepared_chunks
    ]
    verification = await store.verify_index(
        user_id=user_uuid,
        document_id=document.id,
        indexing_version=indexing_version,
        fingerprint=fingerprint,
        manifest_id=manifest.id,
        expected=expected_payload,
        embedding_model=str(identity["embedding_model"]),
        embedding_model_revision=str(identity["embedding_model_revision"]),
        embedding_dimension=int(identity["embedding_dimension"]),
    )
    if not verification["complete"]:
        await store.set_manifest_status(
            manifest.id, status="repair_required"
        )
        raise RuntimeError(
            "Index verification failed: expected embeddings are missing or inconsistent."
        )

    await store.activate_document_index(
        user_id=user_uuid,
        document_id=document.id,
        indexing_version=indexing_version,
        fingerprint=fingerprint,
        chunk_count=len(prepared_chunks),
        embedding_model=str(identity["embedding_model"]),
        embedding_model_revision=str(identity["embedding_model_revision"]),
        embedding_dimension=int(identity["embedding_dimension"]),
        total_pages=result.get("total_pages"),
        manifest_id=manifest.id,
    )

    document = await db_service.get_document_for_user(document.id, user_uuid)
    return {
        "reused": False,
        "repaired": False,
        "indexing_version": indexing_version,
        "document": document,
        "db_document_id": str(document.id),
        "checksum": checksum,
        "pdf_name": document.filename,
        "total_pages": document.total_pages,
        "chunks_created": len(prepared_chunks),
    }


def safe_ingestion_error(error: Exception) -> str:
    """Return a sanitized error that never contains filesystem paths/secrets."""
    if isinstance(error, (ValueError, FileNotFoundError)):
        message = str(error).strip()
        if message and len(message) <= 300 and "\\" not in message and "/" not in message:
            return message
    return "PDF ingestion failed."


async def _mark_ingestion_failure(
    *,
    document,
    user_uuid: UUID,
    error: Exception,
    service: DatabaseService | None = None,
) -> None:
    if document is None:
        return
    db_service = service or _default_db_service()
    safe_error = safe_ingestion_error(error)
    try:
        manifest = None
        if document.indexing_version:
            store = IndexStore(db_service.db)
            manifest = await store.get_manifest(
                document.id, user_uuid, document.indexing_version
            )
        has_previous_complete = bool(
            document.indexing_version
            and manifest is not None
            and manifest.status == "complete"
        )
        has_unverifiable_active_version = bool(
            document.indexing_version and manifest is None
        )
        await db_service.update_document_ingestion(
            document.id,
            "completed" if has_previous_complete else "failed",
            user_id=user_uuid,
            indexing_status=(
                # The previously active index is still intact and usable even
                # though the staged rebuild failed.
                "indexed"
                if has_previous_complete
                else "repair_required"
                if has_unverifiable_active_version
                else "failed"
            ),
            error=safe_error,
        )
    except Exception:
        logger.exception("Failed to record ingestion failure for %s", document.id)


def pdf_upload(
    state: ReactionState,
    user_id: str = None,
    service: DatabaseService | None = None,
) -> dict:
    """Ingest uploaded PDFs into this user's PostgreSQL/pgvector namespace."""
    documents = state.get("uploaded_docs") or []
    db_service = service or _default_db_service()

    if not documents:
        return {
            "pdf_ingested": False,
            "external_doc_available": False,
            "ingestion_results": [],
        }

    ingestion_results: list[dict] = []
    warnings = list(state.get("warnings", []))

    user_uuid: UUID | None = None
    if user_id:
        try:
            user_uuid = UUID(str(user_id))
        except ValueError:
            user_uuid = None

    if user_uuid is None:
        return {
            "pdf_ingested": False,
            "external_doc_available": False,
            "ingestion_results": [
                {
                    "path": Path(path).name,
                    "success": False,
                    "error": "Authenticated user is required for ingestion.",
                }
                for path in documents
            ],
            "warnings": warnings + ["Authenticated user is required for ingestion."],
        }

    for pdf_path in documents:
        document = None
        try:
            result = asyncio.run(_ingest_one(pdf_path, user_uuid, db_service))
            document = result.get("document")
            chunk_count = int(result.get("chunks_created") or 0)
            ingestion_results.append(
                {
                    "path": Path(pdf_path).name,
                    "success": True,
                    "document_id": result["checksum"],
                    "db_document_id": result["db_document_id"],
                    "pdf_name": result["pdf_name"],
                    "total_pages": result.get("total_pages"),
                    "chunks_created": chunk_count,
                    "indexing_version": result.get("indexing_version"),
                    "reused": bool(result.get("reused")),
                    "repaired": bool(result.get("repaired")),
                    "chroma": {
                        "collection": "",
                        "received": chunk_count,
                        "indexed": 0,
                        "skipped": chunk_count,
                        "reused": bool(result.get("reused")),
                    },
                    "bm25": {
                        "received": chunk_count,
                        "indexed": 0 if result.get("reused") else chunk_count,
                        "skipped": chunk_count if result.get("reused") else 0,
                        "reused": bool(result.get("reused")),
                    },
                }
            )
        except Exception as error:
            logger.exception("PDF ingestion failed for %s", Path(pdf_path).name)
            safe_error = safe_ingestion_error(error)
            if document is None:
                try:
                    checksum = compute_sha256(pdf_path)
                    document = asyncio.run(
                        db_service.get_document_by_checksum(user_uuid, checksum)
                    )
                except Exception:
                    document = None
            asyncio.run(
                _mark_ingestion_failure(
                    document=document,
                    user_uuid=user_uuid,
                    error=error,
                    service=db_service,
                )
            )
            ingestion_results.append(
                {
                    "path": Path(pdf_path).name,
                    "success": False,
                    "error": safe_error,
                }
            )
            warnings.append(
                f"Could not ingest '{Path(pdf_path).name}': {safe_error}"
            )

    successful_ingestions = [r for r in ingestion_results if r["success"]]

    return {
        "pdf_ingested": bool(successful_ingestions),
        "external_doc_available": bool(successful_ingestions),
        "ingestion_results": ingestion_results,
        "document_ids": [
            r["document_id"] for r in successful_ingestions if r.get("document_id")
        ],
        "db_document_ids": [
            r["db_document_id"]
            for r in successful_ingestions
            if r.get("db_document_id")
        ],
        "warnings": warnings,
    }
