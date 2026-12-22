import json
import logging
import os
import re
from datetime import datetime

from rdkit import rdBase

from tools.chemistry.RDKit_tool import (
    validate_reaction_product,
    validate_smiles,
)
from tools.prediction.Rxn_predict_tool import PredictionAPIError, ReactionPredictor
from utils.llm import LLMUnavailableError, call_llm
from utils.schema import ReactionState as State


logger = logging.getLogger(__name__)


_CODE_BLOCK = re.compile(r"```(?:smiles)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_SMILES_PREFIX = re.compile(
    r"^(product\s*smiles?|predicted\s*smiles?|smiles|product)\s*[:=]\s*",
    re.IGNORECASE,
)


def _extract_product_smiles(
    response_text: str,
    substrate_smiles: str,
    conditions: dict,
    mechanism: str | None,
    model_reactants: str | None,
) -> str | None:
    """Return the first LLM-proposed SMILES that passes the reaction guards."""
    blocks = [match.group(1) for match in _CODE_BLOCK.finditer(response_text or "")]
    blocks.append(response_text or "")

    for block in blocks:
        for line in block.splitlines():
            line = _SMILES_PREFIX.sub("", line.strip())
            if not line:
                continue

            candidates = [line, *line.split()]
            for candidate in candidates:
                candidate = candidate.strip().strip("`*_").strip(".,;:")
                if not candidate:
                    continue

                attempts = [candidate]
                stripped = candidate.strip("()")
                if stripped != candidate:
                    attempts.append(stripped)

                for attempt in attempts:
                    with rdBase.BlockLogs():
                        validation = validate_smiles(attempt)
                    if not validation.get("is_valid"):
                        continue

                    canonical = validation["canonical_smiles"]
                    reaction = validate_reaction_product(
                        substrate_smiles,
                        canonical,
                        conditions,
                        mechanism,
                        model_reactants,
                    )
                    if reaction.get("is_valid"):
                        return canonical

    return None


def _predict_with_llm(
    state: State,
    canonical_smiles: str,
    mechanism: str | None,
    conditions: dict,
    model_reactants: str | None,
    remote_prediction: str | None,
    remote_reasons: list[str],
    resolved_reagents: list[str] | None = None,
) -> dict:
    """Return a structured LLM fallback result.

    Failure records are intentionally sanitized: they contain provider names
    and exception types only, never response bodies or credentials.
    """
    if os.getenv("ENABLE_LLM_PREDICTION_FALLBACK", "1") == "0":
        return {"status": "disabled"}

    prompt = (
        "You are an expert organic chemist. Predict the single major organic "
        "product of the reaction below. Return ONLY the product as a valid "
        "SMILES string. Do not include names, explanations, or markdown.\n\n"
        f"Substrate: {canonical_smiles}\n"
        f"Mechanism: {mechanism or 'Not provided'}\n"
        f"Conditions: {json.dumps(conditions, default=str)}\n\n"
        "Product SMILES:"
    )

    try:
        response = call_llm(prompt)
    except LLMUnavailableError as error:
        return {"status": "unavailable", "failures": error.failures}
    except Exception as error:
        return {
            "status": "error",
            "error_type": type(error).__name__,
        }

    text = getattr(response, "content", None) or str(response)
    product = _extract_product_smiles(
        text,
        canonical_smiles,
        conditions,
        mechanism,
        model_reactants,
    )
    if not product:
        return {"status": "invalid"}

    return {
        "status": "predicted",
        "prediction": product,
        "confidence": None,
        "metadata": {
            "model": os.getenv(
                "NEMOTRON_MODEL", "nvidia/nemotron-3-ultra-550b-a55b"
            )
            + " (LLM fallback)",
            "version": "1.0",
            "timestamp": datetime.now().isoformat(),
            "used_external_context": bool(state.get("retrieved_context")),
            "conditions_provided": bool(conditions),
            "model_reactants": model_reactants or canonical_smiles,
            "resolved_reagents": resolved_reagents or [],
            "fallback": True,
            "remote_prediction": remote_prediction,
            "remote_rejection_reasons": remote_reasons,
        },
    }


def predict_reaction(state: State):
    """Build the deployed-model request from the shared workflow state."""
    canonical_smiles = state.get("canonical_smiles") or ""
    original_smiles = state.get("smiles") or ""
    # Mechanism is optional throughout Phase 1. Existing clients may still
    # send it; it is forwarded as advisory context but never required or
    # inferred.
    mechanism = state.get("mechanism")
    conditions = state.get("conditions", {})

    if not canonical_smiles:
        raise ValueError(
            "Prediction requires a validated canonical SMILES string."
        )

    # A validated LLM fallback is deterministic for the same request. Reuse it
    # when the supervisor retries retrieval instead of calling the LLM again.
    previous_metadata = state.get("prediction_metadata") or {}
    if previous_metadata.get("fallback") and state.get("prediction"):
        return {
            "prediction": state.get("prediction"),
            "confidence": state.get("confidence"),
            "mechanism": mechanism,
            "prediction_metadata": previous_metadata,
            "status": "predicted",
        }

    model_request = {
        "canonical_smiles": canonical_smiles,
        "original_smiles": original_smiles,
        "mechanism": mechanism,
        "conditions": conditions,
        "retrieved_context": state.get("retrieved_context", []),
    }

    try:
        predictor = ReactionPredictor(model_request)
        try:
            prediction_result = predictor.predict()
        finally:
            predictor.close()
    except (PredictionAPIError, ValueError) as error:
        failure = {
            "stage": "remote_model",
            "error_type": type(error).__name__,
        }
        logger.warning("Prediction model unavailable: %s", failure)
        failure_metadata = None
        if isinstance(error, PredictionAPIError):
            details = getattr(error, "details", None) or {}
            candidate_metadata = details.get("prediction_metadata")
            if isinstance(candidate_metadata, dict):
                failure_metadata = candidate_metadata
        return {
            "prediction": None,
            "confidence": None,
            "mechanism": mechanism,
            "prediction_metadata": failure_metadata,
            "prediction_failure": failure,
            "warnings": state.get("warnings", []) + [
                "Prediction service unavailable."
            ],
            "status": "failed",
        }

    remote_prediction = prediction_result.get("prediction")
    metadata = prediction_result.get("prediction_metadata") or {}

    # The selected candidate has already passed validate_candidate() in
    # _postprocess_t5v2(). validate_reaction_product() is not applied here
    # because it imposes carbon-count and atom-count restrictions that are
    # not appropriate across all reaction types. The candidate validator
    # (tools/prediction/candidate_validator.py) is the structural validation
    # layer for the ReactionT5v2 path: SMILES parsing, RDKit sanitization,
    # canonicalization validity, and reactant/product identity checks.
    return {
        "prediction": remote_prediction,
        "confidence": prediction_result.get("confidence"),
        "mechanism": prediction_result.get("mechanism"),
        "prediction_metadata": metadata,
        "status": "predicted",
    }
