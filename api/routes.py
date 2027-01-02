import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from Config.settings import get_settings

from agents.supervisor import SupervisorAgent
from api.errors import APIError
from graph.state import create_prediction_state
from schemas.request import FeedbackCreate, PredictionRequest
from schemas.response import (
    FeedbackResponse,
    PredictionDetail,
    PredictionListResponse,
    PredictionResponse,
    PredictionSummary,
)
from services.pdf_inestion_services import pdf_upload
from tools.chemistry.RDKit_tool import validate_smiles

from database.models import ApiKey, HumanReview, Prediction, User
from database.service import DatabaseService
from database.database import Database
from api.auth import (
    get_api_key_record,
    get_current_user,
    require_predict_scope,
    require_reviews_read_scope,
    require_reviews_write_scope,
)
from middleware.rate_limit import (
    client_identity,
    client_ip,
    enforce_rate_limit,
    get_prediction_limiter,
)


router = APIRouter()
logger = logging.getLogger(__name__)

IDEMPOTENCY_ENDPOINT = "POST /predict"
IDEMPOTENCY_REPLAYED_HEADER = "Idempotency-Replayed"
_MAX_IDEMPOTENCY_KEY_LENGTH = 255


def _request_idempotency_key(http_request: Request) -> str | None:
    """Return a validated Idempotency-Key header value, or None if absent."""
    raw_value = http_request.headers.get("Idempotency-Key")
    if raw_value is None:
        return None
    key = raw_value.strip()
    if not key:
        raise APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="invalid_idempotency_key",
            message="Idempotency-Key header must not be empty.",
        )
    if len(key) > _MAX_IDEMPOTENCY_KEY_LENGTH:
        raise APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            code="invalid_idempotency_key",
            message=(
                "Idempotency-Key header must be at most "
                f"{_MAX_IDEMPOTENCY_KEY_LENGTH} characters."
            ),
        )
    return key


def _prediction_request_hash(request: PredictionRequest) -> str:
    """Hash the canonical JSON payload; the raw body and credentials are not stored."""
    canonical = json.dumps(
        request.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _prediction_summary(prediction: Prediction) -> PredictionSummary:
    prediction_metadata = prediction.prediction_metadata or {}
    verification_metadata = prediction_metadata.get("verification_metadata")
    verification_metadata = (
        verification_metadata if isinstance(verification_metadata, dict) else {}
    )
    correctness_label = (
        verification_metadata.get("correctness_label")
        or (prediction.validation_results or {}).get("correctness_label")
    )
    return PredictionSummary(
        id=str(prediction.id),
        workflow_run_id=str(prediction.workflow_run_id),
        attempt_no=prediction.attempt_no,
        prediction=prediction.prediction,
        confidence=prediction.confidence,
        prediction_mechanism=prediction.prediction_mechanism,
        verification_status=(
            prediction_metadata.get("verification_status")
        ),
        correctness_label=correctness_label,
        model_name=prediction.model_name,
        model_version=prediction.model_version,
        created_at=prediction.created_at.isoformat(),
    )


def _prediction_detail(prediction: Prediction) -> PredictionDetail:
    return PredictionDetail(
        **_prediction_summary(prediction).model_dump(),
        prediction_metadata=dict(prediction.prediction_metadata or {}),
        validation_results=dict(prediction.validation_results or {}),
        validation_score=prediction.validation_score,
        warnings=list(prediction.warnings or []),
        completed_at=(
            prediction.completed_at.isoformat()
            if prediction.completed_at is not None
            else None
        ),
    )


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
    idempotency_key_header: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        description=(
            "Optional client-generated key (1-255 characters after trimming). "
            "Identical completed requests for the same user replay the stored "
            "response with Idempotency-Replayed: true for 24 hours."
        ),
        examples=["5b0c0c8e-8f6b-4a7e-9d1e-3f1a2b3c4d5e"],
    ),
):
    del idempotency_key_header  # Documentation parameter; validated below.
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

    idempotency_key = _request_idempotency_key(http_request)
    request_hash = (
        _prediction_request_hash(request)
        if idempotency_key is not None
        else None
    )

    # Initialize DB service for idempotency, supervisor, and document checks.
    db = Database()
    db.initialize()
    db_service = DatabaseService(db)
    idempotency_reserved = False

    try:
        if idempotency_key is not None and request_hash is not None:
            acquisition = await db_service.acquire_idempotency_record(
                user_id=user.id,
                endpoint=IDEMPOTENCY_ENDPOINT,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
            if acquisition.state == "replay":
                record = acquisition.record
                if (
                    record is None
                    or record.response_status_code is None
                    or record.response_body is None
                ):
                    raise APIError(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        code="internal_error",
                        message="Stored idempotent response is unavailable.",
                    )
                return JSONResponse(
                    status_code=int(record.response_status_code),
                    content=record.response_body,
                    headers={IDEMPOTENCY_REPLAYED_HEADER: "true"},
                )
            if acquisition.state == "mismatch":
                raise APIError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="idempotency_key_conflict",
                    message=(
                        "Idempotency-Key was already used with a different "
                        "request payload."
                    ),
                )
            if acquisition.state == "in_progress":
                raise APIError(
                    status_code=status.HTTP_409_CONFLICT,
                    code="idempotency_request_in_progress",
                    message=(
                        "A request with this Idempotency-Key is currently "
                        "being processed."
                    ),
                )
            idempotency_reserved = acquisition.state == "acquired"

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

        supervisor = None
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
            supervisor = SupervisorAgent(
                db_service=db_service, user_id=user.id
            )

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
                    "document_count": len(
                        state.get("retrieval_document_ids") or []
                    ),
                    "legacy_pdf_context": bool(request.pdf_context),
                },
                ip_address=client_ip(http_request),
                user_agent=http_request.headers.get("user-agent"),
            )

            # Bound concurrent prediction workflows per worker.
            async with get_prediction_limiter():
                result = await run_in_threadpool(supervisor.run, state)
        except BaseException:
            if (
                supervisor is not None
                and supervisor.workflow_run_id is not None
            ):
                http_request.state.workflow_run_id = str(
                    supervisor.workflow_run_id
                )
            raise

        result = dict(result)
        if supervisor.workflow_run_id is not None:
            result["workflow_run_id"] = str(supervisor.workflow_run_id)
            http_request.state.workflow_run_id = str(
                supervisor.workflow_run_id
            )

        response_model = _build_prediction_response(result)
        response_body = response_model.model_dump(mode="json")
        if (
            idempotency_reserved
            and idempotency_key is not None
            and request_hash is not None
        ):
            if response_model.success:
                await db_service.complete_idempotency_record(
                    user_id=user.id,
                    endpoint=IDEMPOTENCY_ENDPOINT,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    response_status_code=status.HTTP_200_OK,
                    response_body=response_body,
                )
            else:
                # Do not cache failed predictions for 24 hours: release the
                # reservation so the client can retry the same key, e.g.
                # after a model timeout or an aborted workflow.
                await db_service.release_idempotency_record(
                    user_id=user.id,
                    endpoint=IDEMPOTENCY_ENDPOINT,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                )
            idempotency_reserved = False
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=response_body,
        )
    except BaseException:
        if (
            idempotency_reserved
            and idempotency_key is not None
            and request_hash is not None
        ):
            try:
                await db_service.release_idempotency_record(
                    user_id=user.id,
                    endpoint=IDEMPOTENCY_ENDPOINT,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                )
            except BaseException:
                logger.exception("failed to release idempotency reservation")
        raise
    finally:
        await db.close()


def _build_prediction_response(result: dict) -> PredictionResponse:
    """Build the API response from the completed workflow state.

    Legacy prediction metadata fields are preserved unchanged. ProductRanker
    ranking, ranked-selection, and verification metadata are additive so
    clients can trace which candidate was selected and why.
    """
    metadata = {
        **(result.get("prediction_metadata") or {}),
        "workflow_run_id": result.get("workflow_run_id"),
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
        "mechanism_inference": result.get("mechanism_inference"),
        "confidence_assessment": result.get("confidence_assessment"),
        "correctness": result.get("correctness_result")
        or (result.get("verification_metadata") or {}).get("correctness"),
    }
    validation_results = result.get("validation_results") or {}
    product_valid = validation_results.get("product_validation", True)
    correctness = result.get("correctness_result") or {}
    correctness_label = correctness.get("correctness_label")

    return PredictionResponse(
        success=(
            result["status"] == "completed"
            and bool(product_valid)
            and correctness_label != "INCORRECT"
        ),
        prediction=result.get("prediction"),
        confidence=result.get("confidence"),
        mechanism=result.get("mechanism"),
        explanation=result.get("explanation_report"),
        verification={
            "status": result.get("verification_status"),
            "results": result.get("validation_results"),
            "scores": result.get("validation_scores"),
            "correctness": correctness,
        },
        metadata=metadata,
        warnings=result.get("warnings", []),
    )


# ---------------------------------------------------------------------------
# Feedback / Human Review endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/feedback",
    response_model=FeedbackResponse,
    tags=["Feedback"],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_reviews_write_scope)],
)
async def create_feedback(
    request: FeedbackCreate,
    http_request: Request,
    user: User = Depends(get_current_user),
    api_key_record: ApiKey = Depends(get_api_key_record),
):
    """Submit user feedback (accept / reject / correct) for a prediction.

    Maps client decisions onto the existing HumanReview decision constraint:
      - accept  -> approve
      - reject  -> reject
      - correct -> modify (corrected product in edited_fields)

    No automatic retraining is triggered. Feedback is stored as an audit
    record only.
    """
    try:
        run_id = UUID(request.run_id)
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid run ID.",
        ) from error

    db = Database()
    db.initialize()
    db_service = DatabaseService(db)
    try:
        # Verify the workflow run exists and belongs to the user.
        run = await db_service.get_workflow_run(run_id)
        if run is None or run.user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow run not found.",
            )
        http_request.state.workflow_run_id = str(run_id)

        # Map client decision to DB decision constraint.
        decision_map = {
            "accept": "approve",
            "reject": "reject",
            "correct": "modify",
        }
        db_decision = decision_map.get(request.decision)
        if db_decision is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Invalid decision. Must be one of: accept, reject, correct."
                ),
            )

        # Resolve prediction_id if provided and verify ownership.
        prediction_id = None
        prediction = None
        if request.prediction_id:
            try:
                prediction_id = UUID(request.prediction_id)
            except (TypeError, ValueError) as error:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid prediction ID.",
                ) from error
            prediction = await db_service.get_prediction(prediction_id)
            if prediction is None or prediction.workflow_run_id != run_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Prediction not found.",
                )

        # Build payload snapshot from the referenced prediction (or the latest
        # stored prediction when no prediction_id was supplied) for audit.
        payload_snapshot: dict = {}
        snapshot_prediction = prediction
        if snapshot_prediction is None:
            snapshot_prediction = await db_service.get_latest_prediction_for_run(
                run_id
            )
        if snapshot_prediction is not None:
            snapshot_metadata = snapshot_prediction.prediction_metadata or {}
            payload_snapshot = {
                "prediction_id": str(snapshot_prediction.id),
                "prediction": snapshot_prediction.prediction,
                "confidence": snapshot_prediction.confidence,
                "verification_status": snapshot_metadata.get(
                    "verification_status"
                ),
                "mechanism_inference": snapshot_metadata.get(
                    "mechanism_inference"
                ),
                "confidence_assessment": snapshot_metadata.get(
                    "confidence_assessment"
                ),
            }

        # Build edited_fields, ensuring corrected product is captured and
        # validated/canonicalized with RDKit before persistence. No retraining.
        edited_fields = dict(request.edited_fields or {})
        if request.decision == "correct":
            if "prediction" not in edited_fields:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "'correct' decision requires a corrected product in "
                        "edited_fields (e.g. {\"prediction\": \"CC=O\"})."
                    ),
                )
            corrected_smiles = edited_fields.get("prediction")
            if not isinstance(corrected_smiles, str):
                raise APIError(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="invalid_smiles",
                    message=(
                        "Corrected prediction must be a valid SMILES string."
                    ),
                    details={
                        "field": "edited_fields.prediction",
                        "errors": ["Corrected prediction must be a string."],
                    },
                )
            if not corrected_smiles.strip():
                raise APIError(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="invalid_smiles",
                    message=(
                        "Corrected prediction must be a valid SMILES string."
                    ),
                    details={
                        "field": "edited_fields.prediction",
                        "errors": ["Corrected prediction must not be empty."],
                    },
                )
            try:
                smiles_validation = validate_smiles(corrected_smiles)
            except Exception:
                logger.exception("feedback_smiles_validation_failed")
                smiles_validation = {
                    "is_valid": False,
                    "canonical_smiles": None,
                    "errors": ["Invalid SMILES syntax."],
                }
            canonical_smiles = smiles_validation.get("canonical_smiles")
            if not smiles_validation.get("is_valid") or not canonical_smiles:
                raise APIError(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="invalid_smiles",
                    message=(
                        "Corrected prediction must be a valid SMILES string."
                    ),
                    details={
                        "field": "edited_fields.prediction",
                        "errors": list(
                            smiles_validation.get("errors")
                            or ["Invalid SMILES syntax."]
                        ),
                    },
                )
            edited_fields["prediction"] = canonical_smiles

        review = await db_service.create_human_review(
            run_id=run_id,
            reviewer_id=user.id,
            mode="post_prediction",
            decision=db_decision,
            prediction_id=prediction_id,
            comment=request.comment,
            edited_fields=edited_fields,
            payload_snapshot=payload_snapshot,
        )

        await db_service.add_audit_log(
            user_id=user.id,
            action="feedback_submitted",
            resource_type="human_review",
            resource_id=review.id,
            workflow_run_id=run_id,
            details={
                "workflow_run_id": str(run_id),
                "prediction_id": str(prediction_id) if prediction_id else None,
                "decision": db_decision,
                "original_decision": request.decision,
            },
            ip_address=client_ip(http_request),
            user_agent=http_request.headers.get("user-agent"),
        )

        return FeedbackResponse(
            id=str(review.id),
            workflow_run_id=str(review.workflow_run_id),
            prediction_id=str(review.prediction_id) if review.prediction_id else None,
            reviewer_id=str(review.reviewer_id) if review.reviewer_id else None,
            mode=review.mode,
            decision=review.decision,
            comment=review.comment,
            edited_fields=review.edited_fields or {},
            payload_snapshot=review.payload_snapshot or {},
            created_at=review.created_at.isoformat(),
            resolved_at=(
                review.resolved_at.isoformat()
                if review.resolved_at is not None
                else None
            ),
        )
    finally:
        await db.close()


@router.get(
    "/feedback/{run_id}",
    response_model=list[FeedbackResponse],
    tags=["Feedback"],
    dependencies=[Depends(require_reviews_read_scope)],
)
async def list_feedback_for_run(
    run_id: str,
    http_request: Request,
    user: User = Depends(get_current_user),
):
    """List all human reviews / feedback for a workflow run."""
    try:
        run_uuid = UUID(run_id)
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid run ID.",
        ) from error

    db = Database()
    db.initialize()
    db_service = DatabaseService(db)
    try:
        run = await db_service.get_workflow_run(run_uuid)
        if run is None or run.user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow run not found.",
            )
        http_request.state.workflow_run_id = str(run_uuid)

        reviews = await db_service.get_human_reviews_for_run(run_uuid)
        return [
            FeedbackResponse(
                id=str(r.id),
                workflow_run_id=str(r.workflow_run_id),
                prediction_id=str(r.prediction_id) if r.prediction_id else None,
                reviewer_id=str(r.reviewer_id) if r.reviewer_id else None,
                mode=r.mode,
                decision=r.decision,
                comment=r.comment,
                edited_fields=r.edited_fields or {},
                payload_snapshot=r.payload_snapshot or {},
                created_at=r.created_at.isoformat(),
                resolved_at=(
                    r.resolved_at.isoformat() if r.resolved_at is not None else None
                ),
            )
            for r in reviews
        ]
    finally:
        await db.close()


@router.get(
    "/predictions",
    response_model=PredictionListResponse,
    tags=["Predictions"],
    dependencies=[Depends(require_reviews_read_scope)],
)
async def list_predictions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    workflow_status: (
        Literal[
            "initialized",
            "running",
            "human_review",
            "completed",
            "failed",
            "cancelled",
        ]
        | None
    ) = Query(
        default=None,
        alias="status",
        description=(
            "Optional workflow run status filter "
            "(initialized, running, human_review, completed, failed, cancelled)."
        ),
    ),
    user: User = Depends(get_current_user),
):
    """List the authenticated user's stored predictions (newest first)."""
    db = Database()
    db.initialize()
    db_service = DatabaseService(db)
    try:
        predictions, total = await db_service.list_predictions_for_user(
            user.id,
            limit=limit,
            offset=offset,
            status=workflow_status,
        )
        return PredictionListResponse(
            items=[_prediction_summary(p) for p in predictions],
            total=total,
            limit=limit,
            offset=offset,
            has_more=(offset + len(predictions)) < total,
        )
    finally:
        await db.close()


@router.get(
    "/predictions/{run_id}",
    response_model=list[PredictionSummary],
    tags=["Predictions"],
    dependencies=[Depends(require_reviews_read_scope)],
)
async def list_predictions_for_run(
    run_id: str,
    http_request: Request,
    user: User = Depends(get_current_user),
):
    """List all stored predictions (attempts) for a workflow run."""
    try:
        run_uuid = UUID(run_id)
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid run ID.",
        ) from error

    db = Database()
    db.initialize()
    db_service = DatabaseService(db)
    try:
        run = await db_service.get_workflow_run(run_uuid)
        if run is None or run.user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow run not found.",
            )
        http_request.state.workflow_run_id = str(run_uuid)

        predictions = await db_service.get_predictions_for_run(run_uuid)
        return [_prediction_summary(p) for p in predictions]
    finally:
        await db.close()


@router.get(
    "/predictions/{run_id}/{prediction_id}",
    response_model=PredictionDetail,
    tags=["Predictions"],
    dependencies=[Depends(require_reviews_read_scope)],
)
async def get_prediction(
    run_id: str,
    prediction_id: str,
    http_request: Request,
    user: User = Depends(get_current_user),
):
    """Get a single stored prediction with full metadata."""
    try:
        run_uuid = UUID(run_id)
        pred_uuid = UUID(prediction_id)
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ID format.",
        ) from error

    db = Database()
    db.initialize()
    db_service = DatabaseService(db)
    try:
        run = await db_service.get_workflow_run(run_uuid)
        if run is None or run.user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow run not found.",
            )
        http_request.state.workflow_run_id = str(run_uuid)

        prediction = await db_service.get_prediction(pred_uuid)
        if prediction is None or prediction.workflow_run_id != run_uuid:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Prediction not found.",
            )
        return _prediction_detail(prediction)
    finally:
        await db.close()
