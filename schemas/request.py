from typing import Any, Dict, List

from pydantic import BaseModel, Field


class PredictionRequest(BaseModel):
    """
    Incoming request from Swagger/UI.
    """

    reactants: str = Field(
        ...,
        description="Reaction SMILES"
    )

    mechanism: str | None = Field(
        default=None,
        description=(
            "Optional reaction mechanism (SN1, SN2, Oxidation...). "
            "Mechanism is never required or inferred for prediction."
        ),
    )

    conditions: Dict[str, Any] = Field(
        default_factory=dict
    )

    pdf_context: List[str] = Field(
        default_factory=list,
        description=(
            "DEPRECATED compatibility input: legacy server-side PDF paths. "
            "Disabled by default in production; clients must upload through "
            "/documents/upload and send the returned db_document_id values in "
            "document_ids instead."
        ),
    )

    document_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Database document UUIDs (the db_document_id values returned by "
            "/documents/upload). Documents must belong to the authenticated "
            "user, be active, and have a completed indexed version. Requires "
            "the documents:read API key scope."
        ),
    )

    metadata: Dict[str, Any] = Field(
        default_factory=dict
    )
    # user_id is deliberately not accepted from clients. The backend derives
    # it from the authenticated API key.


class FeedbackCreate(BaseModel):
    """Request to create a human review / feedback record for a prediction.

    Decisions map onto the existing HumanReview decision constraint:
      - accept  -> approve
      - reject  -> reject
      - correct -> modify (corrected product supplied in edited_fields)
    """

    run_id: str = Field(
        ...,
        description="Workflow run ID (UUID string) the prediction belongs to.",
    )
    prediction_id: str | None = Field(
        default=None,
        description="Optional prediction ID (UUID string) the feedback is about.",
    )
    decision: str = Field(
        ...,
        description=(
            "User decision: 'accept', 'reject', or 'correct'. "
            "Mapped internally to approve/reject/modify."
        ),
    )
    comment: str | None = Field(
        default=None,
        description="Optional reviewer comment.",
    )
    edited_fields: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Edited fields. For 'correct' decisions, include the corrected "
            "product under the 'prediction' key, e.g. "
            '{"prediction": "CC=O"}.'
        ),
    )
