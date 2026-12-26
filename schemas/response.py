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