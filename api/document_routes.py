"""Document upload, listing, inspection, reindexing and deletion APIs."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from Config.settings import get_settings
from api.auth import (
    get_current_user,
    get_db_service,
    require_documents_read_scope,
    require_documents_write_scope,
)
from database.index_store import IndexStore
from database.models import Document, DocumentChunk, User
from database.service import DatabaseService
from middleware.rate_limit import client_identity, client_ip, enforce_rate_limit
from services.document_cleanup_service import DocumentCleanupService
from services.pdf_inestion_services import pdf_upload, resolve_storage_path


router = APIRouter(prefix="/documents", tags=["Documents"])

ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/octet-stream",
}


class DocumentUploadResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "document_id": "9f86d081884c7d659a2feaa0c55ad015",
                    "db_document_id": (
                        "3f9c1d2e-8a4b-4c6d-9e0f-123456789abc"
                    ),
                    "checksum": "9f86d081884c7d659a2feaa0c55ad015",
                    "filename": "paper.pdf",
                    "size_bytes": 12345,
                    "total_pages": 10,
                    "chunks_created": 42,
                    "status": "completed",
                    "ingestion_status": "completed",
                    "indexing_status": "indexed",
                    "indexing_version": "v1",
                    "reused": False,
                    "repaired": False,
                }
            ]
        }
    )

    document_id: str = Field(
        ...,
        description=(
            "Legacy upload-response checksum alias. Use db_document_id for "
            "document APIs and /predict document_ids."
        ),
    )
    db_document_id: str = Field(
        ...,
        description=(
            "Database document UUID; pass this to /documents/{document_id} "
            "routes, reindex/delete, and POST /predict document_ids."
        ),
    )
    checksum: str = Field(..., description="SHA-256 content checksum.")
    filename: str
    size_bytes: int
    total_pages: int | None = None
    chunks_created: int | None = None
    status: str = "completed"
    ingestion_status: str = "completed"
    indexing_status: str = "indexed"
    indexing_version: str | None = None
    reused: bool = False
    repaired: bool = False


class DocumentListItem(BaseModel):
    document_id: str = Field(
        ...,
        description="Database document UUID (not the upload checksum).",
    )
    filename: str
    checksum: str
    file_size_bytes: int
    total_pages: int | None
    chunk_count: int
    ingestion_status: str
    indexing_status: str
    indexing_version: str | None
    deletion_status: str
    created_at: str
    updated_at: str


class DocumentListResponse(BaseModel):
    items: list[DocumentListItem]
    total: int
    limit: int
    offset: int


class DocumentDetailResponse(DocumentListItem):
    embedding_model: str | None
    embedding_dimension: int | None
    index_counts: dict[str, int]


class ChunkListResponse(BaseModel):
    document_id: str
    indexing_version: str | None
    items: list[dict]
    total: int
    limit: int
    offset: int


class DeletionResponse(BaseModel):
    document_id: str
    deletion_status: str
    cleanup_job_id: str | None
    message: str


def _upload_root() -> Path:
    settings = get_settings()
    configured = os.getenv(
        "CHEMSTUDIO_UPLOAD_DIRECTORY", settings.upload_directory
    )
    return Path(configured).expanduser().resolve()


def _max_upload_bytes() -> int:
    settings = get_settings()
    configured = os.getenv(
        "MAX_PDF_UPLOAD_BYTES", str(settings.max_pdf_upload_bytes)
    )
    try:
        return max(1, int(configured))
    except ValueError:
        return settings.max_pdf_upload_bytes


def _cleanup_service(
    service: DatabaseService = Depends(get_db_service),
) -> DocumentCleanupService:
    return DocumentCleanupService(service.db)


def _item(document: Document) -> DocumentListItem:
    return DocumentListItem(
        document_id=str(document.id),
        filename=document.filename,
        checksum=document.checksum_sha256,
        file_size_bytes=document.file_size_bytes,
        total_pages=document.total_pages,
        chunk_count=document.chunk_count,
        ingestion_status=document.ingestion_status,
        indexing_status=document.indexing_status,
        indexing_version=document.indexing_version,
        deletion_status=document.deletion_status,
        created_at=document.created_at.isoformat(),
        updated_at=document.updated_at.isoformat(),
    )


async def _read_and_store_pdf(
    file: UploadFile,
    destination: Path,
    max_bytes: int,
) -> int:
    """Stream an upload to disk after validating its PDF signature."""
    temporary = destination.with_name(f".{uuid4().hex}.part")
    total_bytes = 0
    first_chunk = True

    try:
        with temporary.open("wb") as handle:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break

                if first_chunk:
                    first_chunk = False
                    if not chunk.startswith(b"%PDF-"):
                        raise HTTPException(
                            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                            detail="Uploaded file is not a valid PDF.",
                        )

                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail="Uploaded PDF exceeds the size limit.",
                    )
                handle.write(chunk)

        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded PDF is empty.",
            )

        temporary.replace(destination)
        return total_bytes
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        await file.close()


async def _enforce_upload_quota(
    service: DatabaseService, user: User, incoming_bytes: int
) -> None:
    settings = get_settings()
    usage = await service.get_user_storage_usage(user.id)
    if usage["document_count"] >= settings.max_documents_per_user:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Document quota exceeded.",
        )
    if usage["total_bytes"] + incoming_bytes > settings.max_user_storage_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="User storage quota exceeded.",
        )


@router.post(
    "/upload",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_documents_write_scope)],
)
async def upload_document(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    service: DatabaseService = Depends(get_db_service),
) -> DocumentUploadResponse:
    """Store and index one PDF owned by the authenticated user."""
    settings = get_settings()
    await enforce_rate_limit(
        bucket="documents_upload",
        identity=client_identity(request),
        limit=settings.upload_rate_limit_per_minute,
    )

    filename = Path(file.filename or "").name
    if not filename or not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only PDF files are supported.",
        )

    content_type = (file.content_type or "").split(";", 1)[0].strip().lower()
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only PDF files are supported.",
        )

    await _enforce_upload_quota(
        service, user, max(1, file.size or 0)
    )

    root = _upload_root()
    user_directory = (root / str(user.id)).resolve()
    try:
        user_directory.relative_to(root)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid upload destination.",
        ) from error

    user_directory.mkdir(parents=True, exist_ok=True)
    destination = user_directory / f"{uuid4().hex}.pdf"

    size_bytes = await _read_and_store_pdf(
        file, destination, _max_upload_bytes()
    )

    state = {
        "uploaded_docs": [str(destination)],
        "warnings": [],
    }

    try:
        ingestion_update = await run_in_threadpool(
            pdf_upload, state, str(user.id), service
        )
    except Exception as error:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PDF ingestion failed.",
        ) from error

    results = ingestion_update.get("ingestion_results") or []
    ingestion = results[0] if results else {}
    if not ingestion.get("success"):
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=ingestion.get("error") or "PDF ingestion failed.",
        )

    if ingestion.get("reused"):
        destination.unlink(missing_ok=True)

    db_document_id = ingestion.get("db_document_id")
    if not db_document_id:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="PDF ingestion did not return a document ID.",
        )

    document = await service.get_user_document_any_status(
        UUID(str(db_document_id)), user.id
    )
    await service.add_audit_log(
        user_id=user.id,
        action="document_uploaded",
        resource_type="document",
        resource_id=UUID(str(db_document_id)),
        details={
            "checksum": ingestion.get("document_id"),
            "size_bytes": size_bytes,
            "reused": bool(ingestion.get("reused")),
            "repaired": bool(ingestion.get("repaired")),
            "indexing_version": ingestion.get("indexing_version"),
        },
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    return DocumentUploadResponse(
        # Preserved upload-response contract: document_id is the checksum used
        # by existing clients. The database UUID is the authorization key.
        document_id=str(ingestion.get("document_id") or ""),
        db_document_id=str(db_document_id),
        checksum=str(ingestion.get("document_id") or ""),
        filename=filename,
        size_bytes=size_bytes,
        total_pages=ingestion.get("total_pages"),
        chunks_created=ingestion.get("chunks_created"),
        status="completed",
        ingestion_status=document.ingestion_status if document else "completed",
        indexing_status=document.indexing_status if document else "indexed",
        indexing_version=ingestion.get("indexing_version"),
        reused=bool(ingestion.get("reused")),
        repaired=bool(ingestion.get("repaired")),
    )


@router.get(
    "",
    response_model=DocumentListResponse,
    dependencies=[Depends(require_documents_read_scope)],
)
async def list_documents(
    user: User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    ingestion_status: str | None = Query(None),
    service: DatabaseService = Depends(get_db_service),
) -> DocumentListResponse:
    documents, total = await service.list_user_documents(
        user.id,
        limit=limit,
        offset=offset,
        status=status_filter,
        ingestion_status=ingestion_status,
    )
    return DocumentListResponse(
        items=[_item(document) for document in documents],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{document_id}",
    response_model=DocumentDetailResponse,
    dependencies=[Depends(require_documents_read_scope)],
)
async def get_document(
    document_id: UUID,
    user: User = Depends(get_current_user),
    service: DatabaseService = Depends(get_db_service),
) -> DocumentDetailResponse:
    document = await service.get_user_document_any_status(document_id, user.id)
    if document is None or document.deletion_status == "deleted":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )
    store = IndexStore(service.db)
    counts = await store.document_index_counts(
        user_id=user.id, document_id=document.id
    )
    base = _item(document)
    return DocumentDetailResponse(
        **base.model_dump(),
        embedding_model=document.embedding_model,
        embedding_dimension=document.embedding_dimension,
        index_counts=counts,
    )


@router.get(
    "/{document_id}/chunks",
    response_model=ChunkListResponse,
    dependencies=[Depends(require_documents_read_scope)],
)
async def list_document_chunks(
    document_id: UUID,
    user: User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    service: DatabaseService = Depends(get_db_service),
) -> ChunkListResponse:
    document = await service.get_document_for_user(document_id, user.id)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )
    if not document.indexing_version:
        return ChunkListResponse(
            document_id=str(document.id),
            indexing_version=None,
            items=[],
            total=0,
            limit=limit,
            offset=offset,
        )

    async with service.db.session() as session:
        base = (
            select(DocumentChunk)
            .where(DocumentChunk.document_id == document.id)
            .where(DocumentChunk.user_id == user.id)
            .where(DocumentChunk.indexing_version == document.indexing_version)
        )
        rows = (
            await session.execute(
                base.order_by(DocumentChunk.chunk_index)
                .limit(limit)
                .offset(offset)
            )
        ).scalars().all()
        total = await session.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.document_id == document.id)
            .where(DocumentChunk.user_id == user.id)
            .where(DocumentChunk.indexing_version == document.indexing_version)
        )

    return ChunkListResponse(
        document_id=str(document.id),
        indexing_version=document.indexing_version,
        items=[
            {
                "chunk_id": row.chunk_id,
                "chunk_index": row.chunk_index,
                "page_number": row.page_number,
                "section_heading": row.section_heading,
                "content_hash": row.content_hash,
                "token_count": row.token_count,
                "text": row.chunk_text,
            }
            for row in rows
        ],
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )


@router.delete(
    "/{document_id}",
    response_model=DeletionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_documents_write_scope)],
)
async def delete_document(
    document_id: UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    service: DatabaseService = Depends(get_db_service),
    cleanup: DocumentCleanupService = Depends(_cleanup_service),
) -> DeletionResponse:
    document, job = await cleanup.schedule_document_deletion(
        document_id=document_id, user_id=user.id
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )

    if job is not None:
        background_tasks.add_task(cleanup.process_job, job.id)

    await service.add_audit_log(
        user_id=user.id,
        action="document_deletion_scheduled",
        resource_type="document",
        resource_id=document.id,
        details={"cleanup_job_id": str(job.id) if job else None},
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    return DeletionResponse(
        document_id=str(document.id),
        deletion_status=document.deletion_status,
        cleanup_job_id=str(job.id) if job else None,
        message=(
            "Deletion scheduled. Document is excluded from retrieval "
            "immediately; cleanup runs asynchronously."
        ),
    )


@router.post(
    "/{document_id}/reindex",
    response_model=DocumentUploadResponse,
    dependencies=[Depends(require_documents_write_scope)],
)
async def reindex_document(
    document_id: UUID,
    request: Request,
    user: User = Depends(get_current_user),
    service: DatabaseService = Depends(get_db_service),
) -> DocumentUploadResponse:
    document = await service.get_document_for_user(document_id, user.id)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )

    try:
        stored_path = resolve_storage_path(user.id, document.object_key)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Stored document path is invalid.",
        ) from error
    if not stored_path.exists():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Stored document file is missing.",
        )

    state = {"uploaded_docs": [str(stored_path)], "warnings": []}
    ingestion_update = await run_in_threadpool(
        pdf_upload, state, str(user.id), service
    )
    results = ingestion_update.get("ingestion_results") or []
    ingestion = results[0] if results else {}
    if not ingestion.get("success"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=ingestion.get("error") or "Document reindex failed.",
        )

    refreshed = await service.get_user_document_any_status(document.id, user.id)
    await service.add_audit_log(
        user_id=user.id,
        action="document_reindexed",
        resource_type="document",
        resource_id=document.id,
        details={
            "indexing_version": ingestion.get("indexing_version"),
            "reused": bool(ingestion.get("reused")),
            "repaired": bool(ingestion.get("repaired")),
        },
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return DocumentUploadResponse(
        document_id=str(document.id),
        db_document_id=str(document.id),
        checksum=document.checksum_sha256,
        filename=document.filename,
        size_bytes=document.file_size_bytes,
        total_pages=refreshed.total_pages if refreshed else document.total_pages,
        chunks_created=refreshed.chunk_count if refreshed else document.chunk_count,
        status=refreshed.ingestion_status if refreshed else "completed",
        ingestion_status=refreshed.ingestion_status if refreshed else "completed",
        indexing_status=refreshed.indexing_status if refreshed else "indexed",
        indexing_version=ingestion.get("indexing_version"),
        reused=bool(ingestion.get("reused")),
        repaired=bool(ingestion.get("repaired")),
    )
