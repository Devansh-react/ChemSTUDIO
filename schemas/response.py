from typing import Any, Dict, Optional, List


from pydantic import BaseModel, ConfigDict, Field


class PredictionResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "prediction": "CC=O",
                    "confidence": 0.92,
                    "mechanism": "Oxidation",
                    "explanation": "Mock explanation report.",
                    "verification": {
                        "status": "verified",
                        "results": {},
                        "scores": {},
                    },
                    "metadata": {
                        "workflow_run_id": "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10",
                        "verification_status": "verified",
                        "selection_metadata": {
                            "selection_mode": "legacy_verification"
                        },
                    },
                    "warnings": [],
                }
            ]
        }
    )

    success: bool = Field(
        ...,
        description=(
            "True only when the workflow completed with a chemically valid "
            "product; false for failed/unverified workflow failure outcomes."
        ),
        examples=[True],
    )
    prediction: Optional[str] = Field(
        ...,
        description="Selected product SMILES, or null when no valid product exists.",
        examples=["CC=O"],
    )
    confidence: Optional[float] = Field(
        default=None,
        description=(
            "Model confidence when provided by the predictor; null when the "
            "model did not supply an assessed value."
        ),
        examples=[0.92],
    )
    mechanism: Optional[str] = Field(
        ...,
        description="Mechanism supplied by the client or resolved by the workflow.",
        examples=["Oxidation"],
    )
    explanation: Optional[str] = Field(
        ...,
        description="Human-readable explanation report when available.",
        examples=["Mock explanation report."],
    )
    verification: Optional[Dict] = Field(
        ...,
        description=(
            "Verification status, validation results, and validation scores. "
            "Verified is structural/provenance verification, not chemical truth; "
            "correctness is separately reported as CORRECT, INCORRECT, or UNCERTAIN."
        ),
    )
    metadata: Dict[str, Any] = Field(
        ...,
        description=(
            "Additive workflow metadata: workflow_run_id, document_ids "
            "(checksums), ingestion_results (including db_document_id), "
            "retrieved_context, product_ranking, selected_candidate, "
            "selection_metadata, verification metadata, mechanism_inference, "
            "and confidence_assessment."
        ),
    )

    warnings: List[str] = Field(
        default_factory=list,
        description="Non-fatal warnings and failure diagnostics.",
        examples=[[]],
    )


class PredictionSummary(BaseModel):
    """Summary of a stored prediction for retrieval endpoints."""

    id: str = Field(
        ...,
        description="Prediction row UUID.",
        examples=["9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b"],
    )
    workflow_run_id: str = Field(
        ...,
        description="Workflow run UUID this prediction belongs to.",
        examples=["6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10"],
    )
    attempt_no: int = Field(
        ...,
        description="1-based attempt number within the workflow run.",
        examples=[1],
    )
    prediction: str = Field(..., examples=["CC=O"])
    confidence: Optional[float] = Field(default=None, examples=[0.92])
    prediction_mechanism: Optional[str] = Field(default=None, examples=["Oxidation"])
    correctness_label: Optional[str] = Field(
        default=None,
        description=(
            "Authoritative product correctness label: CORRECT, INCORRECT, "
            "or UNCERTAIN."
        ),
        examples=["UNCERTAIN"],
    )
    verification_status: Optional[str] = Field(
        default=None,
        description="Persisted verification status (verified or unverified).",
        examples=["verified"],
    )
    model_name: Optional[str] = Field(default=None, examples=["reactiont5v2"])
    model_version: Optional[str] = Field(default=None, examples=["1.0"])
    created_at: str = Field(..., description="ISO-8601 creation timestamp.")


class PredictionDetail(PredictionSummary):
    """Full stored prediction detail including audit/replay metadata."""

    prediction_metadata: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Full persisted JSONB metadata including finalized, product_ranking, "
            "selected_candidate, selection_metadata, verification_metadata, "
            "mechanism_inference, and confidence_assessment when present."
        ),
    )
    validation_results: Dict[str, Any] = Field(default_factory=dict)
    validation_score: Optional[float] = None
    warnings: List[str] = Field(default_factory=list)
    completed_at: Optional[str] = Field(
        default=None,
        description="ISO-8601 completion timestamp, or null.",
    )


class PredictionListResponse(BaseModel):
    """Paginated user-scoped list of stored predictions."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "items": [
                        {
                            "id": "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b",
                            "workflow_run_id": (
                                "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10"
                            ),
                            "attempt_no": 2,
                            "prediction": "CC=O",
                            "confidence": None,
                            "prediction_mechanism": "Oxidation",
                            "verification_status": "verified",
                            "model_name": "reactiont5v2",
                            "model_version": "1.0",
                            "created_at": "2026-12-28T00:00:00",
                        }
                    ],
                    "total": 1,
                    "limit": 50,
                    "offset": 0,
                    "has_more": False,
                }
            ]
        }
    )

    items: List[PredictionSummary]
    total: int = Field(..., description="Total matching predictions for the user.")
    limit: int = Field(..., description="Applied page size (1-200).")
    offset: int = Field(..., description="Applied page offset.")
    has_more: bool = Field(
        ...,
        description="True when more predictions exist after this page.",
    )


class ErrorDetail(BaseModel):
    """Stable error payload returned for every non-2xx API response."""

    code: str = Field(..., description="Machine-readable error code.")
    message: str = Field(..., description="Sanitized human-readable message.")
    details: Any = Field(
        default=None,
        description=(
            "Optional structured error details. Never contains internal "
            "exception text or credentials."
        ),
    )
    request_id: Optional[str] = Field(
        default=None,
        description="Request correlation ID; matches the X-Request-ID header.",
    )
    workflow_run_id: Optional[str] = Field(
        default=None,
        description=(
            "Workflow run ID when the error relates to an existing run; "
            "otherwise null."
        ),
    )


class ErrorEnvelope(BaseModel):
    """Standard error envelope for all non-2xx API responses."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "error": {
                        "code": "request_timeout",
                        "message": "Request timed out.",
                        "details": None,
                        "request_id": "client-correlation-id",
                        "workflow_run_id": None,
                    }
                }
            ]
        }
    )

    error: ErrorDetail


class FeedbackResponse(BaseModel):
    """Response for a created or retrieved human review / feedback record."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "5d0b8b9a-2c4e-4f6a-8b7c-1d2e3f4a5b6c",
                    "workflow_run_id": (
                        "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10"
                    ),
                    "prediction_id": (
                        "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b"
                    ),
                    "reviewer_id": "3f9c1d2e-8a4b-4c6d-9e0f-123456789abc",
                    "mode": "post_prediction",
                    "decision": "modify",
                    "comment": "Corrected oxidation product.",
                    "edited_fields": {"prediction": "CCO"},
                    "payload_snapshot": {
                        "prediction_id": (
                            "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b"
                        ),
                        "prediction": "CC=O",
                    },
                    "created_at": "2026-12-28T00:00:00",
                    "resolved_at": None,
                }
            ]
        }
    )

    id: str
    workflow_run_id: str
    prediction_id: Optional[str] = None
    reviewer_id: Optional[str] = None
    mode: str
    decision: str = Field(
        ...,
        description="Stored decision: approve (accept), reject, or modify (correct).",
        examples=["modify"],
    )
    comment: Optional[str] = None
    edited_fields: Dict[str, Any] = Field(default_factory=dict)
    payload_snapshot: Dict[str, Any] = Field(default_factory=dict)
    created_at: str
    resolved_at: Optional[str] = None
