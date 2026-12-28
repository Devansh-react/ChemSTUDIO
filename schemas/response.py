from typing import Any, Dict, Optional, List


from pydantic import BaseModel, Field


class PredictionResponse(BaseModel):

    success: bool
    prediction: Optional[str]
    confidence: Optional[float] = None
    mechanism: Optional[str]
    explanation: Optional[str]
    verification: Optional[Dict]
    metadata: Dict[str, Any]

    warnings: List[str] = []


class PredictionSummary(BaseModel):
    """Summary of a stored prediction for retrieval endpoints."""

    id: str
    workflow_run_id: str
    attempt_no: int
    prediction: str
    confidence: Optional[float] = None
    prediction_mechanism: Optional[str] = None
    verification_status: Optional[str] = None
    model_name: Optional[str] = None
    model_version: Optional[str] = None
    created_at: str


class PredictionDetail(PredictionSummary):
    """Full stored prediction detail including audit/replay metadata."""

    prediction_metadata: Dict[str, Any] = Field(default_factory=dict)
    validation_results: Dict[str, Any] = Field(default_factory=dict)
    validation_score: Optional[float] = None
    warnings: List[str] = Field(default_factory=list)
    completed_at: Optional[str] = None


class PredictionListResponse(BaseModel):
    """Paginated user-scoped list of stored predictions."""

    items: List[PredictionSummary]
    total: int
    limit: int
    offset: int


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

    error: ErrorDetail


class FeedbackResponse(BaseModel):
    """Response for a created or retrieved human review / feedback record."""

    id: str
    workflow_run_id: str
    prediction_id: Optional[str] = None
    reviewer_id: Optional[str] = None
    mode: str
    decision: str
    comment: Optional[str] = None
    edited_fields: Dict[str, Any] = {}
    payload_snapshot: Dict[str, Any] = {}
    created_at: str
    resolved_at: Optional[str] = None