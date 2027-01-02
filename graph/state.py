from utils.schema import ReactionState as State

def create_prediction_state(
    smiles: str,
    conditions: dict,
    mechanism: str | None = None,
    uploaded_docs: list[str] | None = None,
) -> State:

    return {
        "user_query": f"Predict the product of reaction: {smiles}",
        "task_type": "prediction",

        "smiles": smiles,
        "canonical_smiles": None,
        "conditions": conditions,

        "uploaded_docs": uploaded_docs or [],
        "user_id": None,
        "document_ids": [],
        "retrieval_document_ids": [],
        "pdf_ingested": False,
        "external_doc_available": bool(uploaded_docs),
        "retrieved_context": [],
        "ingestion_results": [],
        "reference_evidence": [],
        "reference_product": None,

        "prediction": None,
        "confidence": None,
        "mechanism": mechanism,
        "prediction_metadata": None,
        "prediction_failure": None,
        "original_prediction": None,
        "selected_candidate": None,
        "selection_metadata": None,
        "verification_metadata": None,
        "verification_status": None,
        "correctness_result": None,
        "mechanism_inference": None,
        "confidence_assessment": None,
        "confidence_level": None,

        "validation_results": {},
        "validation_scores": {},

        "human_feedback": {
            "mode": "pre_prediction",
            "decision": "approve",
            "comment": "",
            "edited_fields": {}
        },

        "explanation_report": None,
        "warnings": [],

        "retry_count": {
            "predictor": 0,
            "retriever": 0,
            "verifier": 0,
            "workflow": 0,
        },

        "status": "initialized",
        "current_agent": "supervisor",
        "workflow_error": None,
        "messages": [],
    }
