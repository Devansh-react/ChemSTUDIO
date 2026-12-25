import os
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from Config.settings import get_settings

from agents.supervisor import SupervisorAgent
from graph.state import create_prediction_state
from schemas.request import PredictionRequest
from schemas.response import PredictionResponse
from services.pdf_inestion_services import pdf_upload

from database.models import ApiKey, User
from database.service import DatabaseService
from database.database import Database
from api.auth import (
    get_api_key_record,
    get_current_user,
    require_predict_scope,
)
from middleware.rate_limit import (
    client_identity,
    client_ip,
    enforce_rate_limit,
    get_prediction_limiter,
)


router = APIRouter()


async def _resolve_document_ids(
    db_service: DatabaseService,
    user_id: UUID,
    raw_document_ids: list[str],
) -> tuple[list[str], list[str], list[dict]]:
    """Resolve owned, active, indexed database document UUIDs.

    Returns ``(checksums, database_ids, ingestion_results)``. Checksums are
    retained in response metadata for backward compatibility; pgvector
    retrieval receives only verified database UUIDs.
    """
    checksums: list[str] = []
    database_ids: list[str] = []
    ingestion_results: list[dict] = []

    for raw_document_id in raw_document_ids:
        try:
            document_id = UUID(str(raw_document_id))
        except (TypeError, ValueError) as error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid document ID.",
            ) from error

        document = await db_service.get_document_for_user(
            document_id, user_id
        )
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document not found.",
            )
        if document.deletion_status != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document is pending deletion.",
            )
        if (
            document.ingestion_status != "completed"
            or document.indexing_status != "indexed"
            or not document.indexing_version
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document index is not ready.",
            )

        if document.checksum_sha256 not in checksums:
            checksums.append(document.checksum_sha256)
        if str(document.id) not in database_ids:
            database_ids.append(str(document.id))

        ingestion_results.append(
            {
                "success": True,
                "document_id": document.checksum_sha256,
                "db_document_id": str(document.id),
                "pdf_name": document.filename,
                "total_pages": document.total_pages,
                "chunks_created": document.chunk_count,
                "indexing_version": document.indexing_version,
                "reused": True,
            }
        )

    return checksums, database_ids, ingestion_results


def _legacy_pdf_roots() -> list[Path]:
    """Return allowed roots for the deprecated server-path PDF input."""
    settings = get_settings()
    configured = os.getenv(
        "PDF_CONTEXT_ALLOWED_ROOTS",
        settings.pdf_context_allowed_roots,
    )
    raw_roots = [
        root.strip()
        for root in configured.split(os.pathsep)
        if root.strip()
    ]
    raw_roots.append(
        os.getenv(
            "CHEMSTUDIO_UPLOAD_DIRECTORY",
            settings.upload_directory,
        )
    )
    roots: list[Path] = []
    for raw_root in raw_roots:
        root = Path(raw_root).expanduser().resolve()
        if root not in roots:
            roots.append(root)
    return roots


def _validate_legacy_pdf_paths(paths: list[str]) -> None:
    """Reject legacy pdf_context paths outside configured upload roots."""
    roots = _legacy_pdf_roots()
    for raw_path in paths:
        candidate = Path(raw_path).expanduser()
        if candidate.suffix.lower() != ".pdf":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="pdf_context entries must be PDF files",
            )
        resolved = candidate.resolve()
        normalized = os.path.normcase(str(resolved))
        allowed = any(
            normalized == os.path.normcase(str(root))
            or normalized.startswith(
                os.path.normcase(str(root)) + os.sep
            )
            for root in roots
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "pdf_context paths must be inside the upload "
                    "directory or PDF_CONTEXT_ALLOWED_ROOTS"
                ),
            )


@router.post(
    "/predict",
    response_model=PredictionResponse,
    tags=["Reaction_Prediction"],
    dependencies=[Depends(require_predict_scope)],
)
async def predict(
    request: PredictionRequest,
    http_request: Request,
    user: User = Depends(get_current_user),
    api_key_record: ApiKey = Depends(get_api_key_record),
):
    settings = get_settings()
    await enforce_rate_limit(
        bucket="predict",
        identity=client_identity(http_request),
        limit=settings.predict_rate_limit_per_minute,
    )

    if request.pdf_context:
        if not settings.allow_legacy_pdf_context:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Legacy pdf_context server-path input is disabled. "
                    "Upload through /documents/upload and use document_ids."
                ),
            )
        if len(request.pdf_context) > settings.legacy_pdf_context_max_files:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Too many pdf_context files.",
            )
        _validate_legacy_pdf_paths(request.pdf_context)

    if request.document_ids:
        if "documents:read" not in (api_key_record.scopes or []):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="API key missing required scope: 'documents:read'",
            )

    state = create_prediction_state(
        smiles=request.reactants,
        conditions=request.conditions,
        mechanism=request.mechanism,
        uploaded_docs=request.pdf_context,
    )
    state["user_id"] = str(user.id)
    state["retrieval_document_ids"] = []

    # Skip human review for API calls (non-interactive)
    state["skip_human_review"] = True

    # Initialize DB service for supervisor and document ownership checks.
    db = Database()
    db.initialize()
    db_service = DatabaseService(db)

    try:
        # Resolve already-ingested documents supplied by database UUID.
        document_checksums: list[str] = []
        retrieval_document_ids: list[str] = []
        document_ingestion_results: list[dict] = []
        if request.document_ids:
            (
                document_checksums,
                retrieval_document_ids,
                document_ingestion_results,
            ) = await _resolve_document_ids(
                db_service, user.id, request.document_ids
            )
            state["document_ids"] = document_checksums
            state["retrieval_document_ids"] = retrieval_document_ids
            state["pdf_ingested"] = bool(retrieval_document_ids)
            state["external_doc_available"] = bool(retrieval_document_ids)
            state["ingestion_results"] = document_ingestion_results

        # Create supervisor with DB persistence
        supervisor = SupervisorAgent(db_service=db_service, user_id=user.id)

        # Run legacy path-based PDF ingestion only when explicitly enabled.
        if request.pdf_context:
            ingestion_update = await run_in_threadpool(
                pdf_upload, state, str(user.id), db_service
            )
            state.update(ingestion_update)
            combined_checksums = list(
                dict.fromkeys(
                    [
                        *document_checksums,
                        *(ingestion_update.get("document_ids") or []),
                    ]
                )
            )
            combined_db_ids = list(
                dict.fromkeys(
                    [
                        *retrieval_document_ids,
                        *(ingestion_update.get("db_document_ids") or []),
                    ]
                )
            )
            state["document_ids"] = combined_checksums
            state["retrieval_document_ids"] = combined_db_ids
            state["pdf_ingested"] = bool(combined_db_ids)
            state["external_doc_available"] = bool(combined_db_ids)
            state["ingestion_results"] = [
                *document_ingestion_results,
                *(ingestion_update.get("ingestion_results") or []),
            ]

        await db_service.add_audit_log(
            user_id=user.id,
            action="retrieval_requested",
            resource_type="document",
            details={
                "document_count": len(state.get("retrieval_document_ids") or []),
                "legacy_pdf_context": bool(request.pdf_context),
            },
            ip_address=client_ip(http_request),
            user_agent=http_request.headers.get("user-agent"),
        )

        # Bound concurrent prediction workflows per worker.
        async with get_prediction_limiter():
            result = await run_in_threadpool(supervisor.run, state)
    finally:
        await db.close()

    return _build_prediction_response(result)


def _build_prediction_response(result: dict) -> PredictionResponse:
    """Build the API response from the completed workflow state.

    Legacy prediction metadata fields are preserved unchanged. ProductRanker
    ranking, ranked-selection, and verification metadata are additive so
    clients can trace which candidate was selected and why.
    """
    metadata = {
        **(result.get("prediction_metadata") or {}),
        "document_ids": result.get("document_ids", []),
        "ingestion_results": result.get("ingestion_results", []),
        "retrieved_context": result.get("retrieved_context", []),
        "product_ranking": result.get("product_ranking"),
        "product_ranking_version": result.get("product_ranking_version"),
        "product_ranking_method": result.get("product_ranking_method"),
        "original_prediction": result.get("original_prediction"),
        "selected_candidate": result.get("selected_candidate"),
        "selection_metadata": result.get("selection_metadata"),
        "verification_metadata": result.get("verification_metadata"),
        "verification_status": result.get("verification_status"),
    }
    validation_results = result.get("validation_results") or {}
    product_valid = validation_results.get("product_validation", True)

    return PredictionResponse(
        success=result["status"] == "completed" and bool(product_valid),
        prediction=result.get("prediction"),
        confidence=result.get("confidence"),
        mechanism=result.get("mechanism"),
        explanation=result.get("explanation_report"),
        verification={
            "status": result.get("verification_status"),
            "results": result.get("validation_results"),
            "scores": result.get("validation_scores"),
        },
        metadata=metadata,
        warnings=result.get("warnings", []),
    )
