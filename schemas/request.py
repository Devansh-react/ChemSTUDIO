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
            "Legacy server-side PDF paths. Prefer document_ids for uploads "
            "made through /documents/upload."
        ),
    )

    document_ids: List[str] = Field(
        default_factory=list,
        description=(
            "Database document IDs returned by /documents/upload. "
            "The documents must belong to the authenticated user."
        ),
    )

    metadata: Dict[str, Any] = Field(
        default_factory=dict
    )
    # user_id is deliberately not accepted from clients. The backend derives
    # it from the authenticated API key.
