import json
import os
import re
from datetime import datetime

from rdkit import rdBase

from tools.chemistry.RDKit_tool import (
    validate_reaction_product,
    validate_smiles,
)
from tools.prediction.Rxn_predict_tool import PredictionAPIError, ReactionPredictor
from utils.llm import call_llm
from utils.schema import ReactionState as State


_CODE_BLOCK = re.compile(r"```(?:smiles)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_SMILES_PREFIX = re.compile(
    r"^(product\s*smiles?|predicted\s*smiles?|smiles|product)\s*[:=]\s*",
    re.IGNORECASE,
)


def _extract_product_smiles(
    response_text: str,
    substrate_smiles: str,
    conditions: dict,
    mechanism: str,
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
    mechanism: str,
    conditions: dict,
    model_reactants: str | None,
    remote_prediction: str | None,
    remote_reasons: list[str],
    resolved_reagents: list[str] | None = None,
) -> dict | None:
    if os.getenv("ENABLE_LLM_PREDICTION_FALLBACK", "1") == "0":
        return None

    prompt = (
        "You are an expert organic chemist. Predict the single major organic "
        "product of the reaction below. Return ONLY the product as a valid "
        "SMILES string. Do not include names, explanations, or markdown.\n\n"
        f"Substrate: {canonical_smiles}\n"
        f"Mechanism: {mechanism}\n"
        f"Conditions: {json.dumps(conditions, default=str)}\n\n"
        "Product SMILES:"
    )

    try:
        response = call_llm(prompt)
    except Exception:
        return None

    text = getattr(response, "content", None) or str(response)
    product = _extract_product_smiles(
        text,
        canonical_smiles,
        conditions,
        mechanism,
        model_reactants,
    )
    if not product:
        return None

    return {
        "prediction": product,
        "confidence": 0.65,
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
    mechanism = state.get("mechanism") or ""
    conditions = state.get("conditions", {})

    if not canonical_smiles:
        raise ValueError(
            "Prediction requires a validated canonical SMILES string."
        )

    if not mechanism:
        raise ValueError(
            "Prediction requires a reaction mechanism."
        )

    # A validated LLM fallback is deterministic for the same request. Reuse it
    # when the supervisor retries retrieval instead of calling the LLM again.
    previous_metadata = state.get("prediction_metadata") or {}
    if previous_metadata.get("fallback") and state.get("prediction"):
        return {
            "prediction": state.get("prediction"),
            "confidence": state.get("confidence") or 0.0,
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
        return {
            "prediction": None,
            "confidence": 0.0,
            "mechanism": mechanism,
            "prediction_metadata": None,
            "warnings": state.get("warnings", []) + [
                f"Prediction service unavailable: {error}"
            ],
            "status": "failed",
        }

    remote_prediction = prediction_result.get("prediction")
    metadata = prediction_result.get("prediction_metadata") or {}
    model_reactants = metadata.get("model_reactants")
    resolved_reagents = metadata.get("resolved_reagents") or []

    remote_validation = validate_reaction_product(
        canonical_smiles,
        remote_prediction or "",
        conditions,
        mechanism,
        model_reactants,
    )

    if not remote_validation.get("is_valid", False):
        fallback = _predict_with_llm(
            state,
            canonical_smiles,
            mechanism,
            conditions,
            model_reactants,
            remote_prediction,
            remote_validation.get("reasons", []),
            resolved_reagents,
        )
        if fallback:
            return {
                "prediction": fallback["prediction"],
                "confidence": fallback["confidence"],
                "mechanism": mechanism,
                "prediction_metadata": fallback["metadata"],
                "warnings": state.get("warnings", []) + [
                    "Remote model output rejected ("
                    + "; ".join(remote_validation.get("reasons", []))
                    + "); used LLM fallback prediction."
                ],
                "status": "predicted",
            }

        return {
            "prediction": remote_prediction,
            "confidence": prediction_result.get("confidence") or 0.0,
            "mechanism": prediction_result.get("mechanism"),
            "prediction_metadata": metadata,
            "warnings": state.get("warnings", []) + [
                "Remote model output failed validation: "
                + "; ".join(remote_validation.get("reasons", []))
            ],
            "status": "predicted",
        }

    return {
        "prediction": remote_prediction,
        "confidence": prediction_result.get("confidence") or 0.0,
        "mechanism": prediction_result.get("mechanism"),
        "prediction_metadata": metadata,
        "status": "predicted",
    }
