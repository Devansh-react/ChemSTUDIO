"""Confidence and uncertainty assessment agent.

Produces a non-probabilistic confidence assessment for a reaction prediction
by combining four independent, explicitly separated signals:

  1. Model beam score (raw ReactionT5v2 score) — not a probability, not
     calibrated, used only as relative ranking evidence.
  2. ProductRanker score (deterministic factor score, 0-100) — a heuristic
     ranking score, not a calibrated probability.
  3. Structural validity (RDKit parse/canonicalization) — binary pass/fail.
  4. Reaction correctness (verifier status: verified / unverified) — whether
     the candidate passed structural + provenance verification.

The assessment produces a confidence LEVEL (high / medium / low / uncertain)
and explicit uncertainty indicators. It never returns a calibrated
probability in [0,1] and never claims chemical correctness from structural
validation alone.

Design principles:
  - No calibrated probabilities: confidence is an ordinal level, not a score.
  - Signal separation: each input is documented and weighted transparently.
  - Honest uncertainty: "uncertain" when signals conflict or are absent.
  - Never breaks the workflow: all exceptions are caught and recorded.
"""

from __future__ import annotations

from typing import Any

from rdkit import Chem

from utils.schema import ReactionState as State

CONFIDENCE_VERSION = "1.0.0"

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
CONFIDENCE_UNCERTAIN = "uncertain"

# Weights for combining signals into a raw 0-100 confidence index. These are
# heuristic weights, not learned probabilities. They sum to 100.
_WEIGHT_VERIFICATION = 40   # verified vs unverified is the strongest signal
_WEIGHT_RANKER = 25         # ProductRanker deterministic score
_WEIGHT_MODEL = 20          # raw model beam score (relative only)
_WEIGHT_STRUCTURAL = 15     # RDKit structural validity

# Thresholds on the raw 0-100 index for level assignment.
_THRESHOLD_HIGH = 70
_THRESHOLD_MEDIUM = 45


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Return a finite float or ``default``."""
    import math

    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _model_score_index(model_score: Any) -> float:
    """Convert a raw model beam score to a 0-100 relative index.

    ReactionT5v2 model_score is a negative log-probability-like value: more
    negative = worse. We map it to 0-100 where 100 is best. Because the
    absolute scale is model-specific and not calibrated, this index is used
    only for relative comparison within a single prediction's candidate set.
    """
    score = _safe_float(model_score)
    # Map negative scores: 0 -> 100, increasingly negative -> lower.
    # score=-0.01 -> ~90; score=-1.0 -> ~37; score=-5.0 -> ~1.
    if score >= 0:
        return 100.0
    return max(0.0, 100.0 + score * 100.0)


def _ranker_score_index(final_score: Any) -> float:
    """Map ProductRanker final_score (0-100 heuristic) to 0-100 index."""
    return _safe_float(final_score, 0.0)


def _structural_valid(prediction: Any) -> bool:
    """True if the predicted product SMILES parses and sanitizes in RDKit.

    This is intentionally a *structural* check only. It says nothing about
    whether the reaction chemistry is correct — that is the verifier's job.
    """
    if not isinstance(prediction, str) or not prediction.strip():
        return False
    try:
        return Chem.MolFromSmiles(prediction) is not None
    except Exception:
        return False


def _structural_index(prediction: Any, validation_results: dict) -> float:
    """Binary structural validity of the predicted product (100 or 0)."""
    if isinstance(prediction, str) and prediction.strip():
        return 100.0 if _structural_valid(prediction) else 0.0
    if isinstance(validation_results, dict):
        if validation_results.get("smiles_validation") is True:
            return 100.0
    return 0.0


def _verification_index(verification_status: str | None) -> float:
    """Binary verification: 100 if verified, 0 if unverified/unknown."""
    if verification_status == "verified":
        return 100.0
    return 0.0


def _score_spread_indicator(
    product_ranking: dict | None,
) -> tuple[float | None, str | None]:
    """Return (spread, indicator_text) between rank-1 and rank-2 scores.

    A small spread means the top choice is not clearly distinguished from the
    runner-up, which increases uncertainty even if the top candidate passes.
    """
    if not isinstance(product_ranking, dict):
        return None, None
    candidates = product_ranking.get("candidates")
    if not isinstance(candidates, list) or len(candidates) < 2:
        return None, None
    try:
        s1 = float(candidates[0].get("final_score", 0) or 0)
        s2 = float(candidates[1].get("final_score", 0) or 0)
    except (TypeError, ValueError):
        return None, None
    spread = abs(s1 - s2)
    if spread < 5:
        indicator = "narrow_score_spread"
    elif spread < 15:
        indicator = "moderate_score_spread"
    else:
        indicator = "clear_score_spread"
    return spread, indicator


def _combine(
    verification_idx: float,
    ranker_idx: float,
    model_idx: float,
    structural_idx: float,
) -> float:
    """Weighted combination into a 0-100 raw confidence index."""
    return (
        _WEIGHT_VERIFICATION * verification_idx / 100.0
        + _WEIGHT_RANKER * ranker_idx / 100.0
        + _WEIGHT_MODEL * model_idx / 100.0
        + _WEIGHT_STRUCTURAL * structural_idx / 100.0
    )


def _assign_level(raw_index: float, spread_indicator: str | None) -> str:
    """Assign an ordinal confidence level from the raw index.

    A narrow score spread can demote high/medium to the next lower level
    because the top candidate is not clearly distinguished.
    """
    if raw_index >= _THRESHOLD_HIGH:
        level = CONFIDENCE_HIGH
    elif raw_index >= _THRESHOLD_MEDIUM:
        level = CONFIDENCE_MEDIUM
    else:
        level = CONFIDENCE_LOW

    # Demote on narrow score spread: the model is not confident in its ranking.
    if level == CONFIDENCE_HIGH and spread_indicator == "narrow_score_spread":
        return CONFIDENCE_MEDIUM
    if level == CONFIDENCE_MEDIUM and spread_indicator == "narrow_score_spread":
        return CONFIDENCE_LOW

    return level


def assess_confidence(
    state: State,
) -> dict[str, Any]:
    """Run the confidence/uncertainty assessment on workflow state.

    Returns a dict with:
      - confidence_level: high / medium / low / uncertain
      - raw_index: 0-100 heuristic confidence index (NOT a probability)
      - signal_scores: per-signal 0-100 scores
      - weights: the weights used (transparent, fixed)
      - uncertainty_indicators: list of human-readable uncertainty flags
      - score_spread: rank-1 vs rank-2 spread (or None)
      - version: assessment version
      - calibrated_probability: always None (explicitly not a probability)
    """
    indicators: list[str] = []

    product_ranking = state.get("product_ranking")
    verification_status = state.get("verification_status")
    validation_results = state.get("validation_results", {}) or {}
    prediction_metadata = state.get("prediction_metadata", {}) or {}
    mechanism_inference = state.get("mechanism_inference") or {}
    selected_candidate = state.get("selected_candidate")
    if not isinstance(selected_candidate, dict):
        selected_candidate = prediction_metadata.get("selected_candidate")
    if not isinstance(selected_candidate, dict):
        selected_candidate = None

    # --- Signal 1: Verification status (reaction correctness) ------------
    verification_idx = _verification_index(verification_status)
    if verification_status != "verified":
        indicators.append("prediction_not_verified")
    if (state.get("selection_metadata") or {}).get("fallback_used"):
        indicators.append("ranker_fallback_used")

    # --- Signal 2: ProductRanker score -----------------------------------
    ranker_idx = 0.0
    ranker_source = "none"
    if isinstance(product_ranking, dict):
        candidates = product_ranking.get("candidates")
        if isinstance(candidates, list) and len(candidates) > 0:
            selected_for_ranking = None
            if selected_candidate is not None and selected_candidate.get(
                "final_score"
            ) is not None:
                selected_for_ranking = selected_candidate
            else:
                top = candidates[0]
                if isinstance(top, dict):
                    selected_for_ranking = top
            if selected_for_ranking is not None:
                ranker_idx = _ranker_score_index(
                    selected_for_ranking.get("final_score")
                )
                ranker_source = (
                    "selected_candidate"
                    if selected_for_ranking is selected_candidate
                    else "product_ranking_rank1"
                )
        if product_ranking.get("all_factors_unavailable"):
            indicators.append("ranker_factors_unavailable")
            ranker_idx = 0.0

    # --- Signal 3: Raw model beam score (relative evidence only) ---------
    model_idx = 0.0
    model_source = "none"
    if isinstance(prediction_metadata, dict):
        # Prefer the final selected candidate's raw model beam score, then the
        # metadata's selected candidate, then the rank-1 model candidate.
        candidates = prediction_metadata.get("candidates")
        model_candidate = selected_candidate
        if model_candidate is not None and model_candidate.get("model_score") is not None:
            model_idx = _model_score_index(model_candidate.get("model_score"))
            model_source = "selected_candidate"
        elif isinstance(candidates, list) and len(candidates) > 0:
            selected_rank = prediction_metadata.get("selected_model_rank")
            matching = next(
                (
                    c
                    for c in candidates
                    if isinstance(c, dict)
                    and selected_rank is not None
                    and c.get("model_rank") == selected_rank
                ),
                None,
            )
            if matching is not None:
                model_idx = _model_score_index(matching.get("model_score"))
                model_source = "selected_model_rank"
            elif isinstance(candidates[0], dict):
                model_idx = _model_score_index(candidates[0].get("model_score"))
                model_source = "model_rank1"

    # --- Signal 4: Structural validity (RDKit parse only) ----------------
    structural_idx = _structural_index(
        state.get("prediction"), validation_results
    )
    if structural_idx == 0.0:
        indicators.append("structural_validation_failed")

    # --- Score spread ----------------------------------------------------
    score_spread, spread_indicator = _score_spread_indicator(product_ranking)
    if spread_indicator == "narrow_score_spread":
        indicators.append("narrow_candidate_score_spread")

    # --- Mechanism inference uncertainty ---------------------------------
    mech_level = mechanism_inference.get("confidence_level") if isinstance(
        mechanism_inference, dict
    ) else None
    if mech_level == "low" or mechanism_inference.get("mechanism") in (
        "uncertain",
        "unknown",
    ):
        indicators.append("mechanism_uncertain_or_unknown")

    # --- Combine ---------------------------------------------------------
    raw_index = _combine(verification_idx, ranker_idx, model_idx, structural_idx)

    # --- Assign level ----------------------------------------------------
    if verification_status not in ("verified", "unverified"):
        # No verification outcome is available: the assessment is genuinely
        # uncertain rather than merely low-confidence.
        indicators.append("verification_status_missing")
        level = CONFIDENCE_UNCERTAIN
    elif verification_status == "unverified":
        # An unverified prediction cannot be high or medium confidence.
        if raw_index >= _THRESHOLD_HIGH:
            raw_index = min(raw_index, _THRESHOLD_HIGH - 1)
        level = _assign_level(raw_index, spread_indicator)
        if level in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM):
            level = CONFIDENCE_LOW
    else:
        level = _assign_level(raw_index, spread_indicator)

    # If mechanism is unknown/uncertain, cap at medium (or low if medium).
    if mechanism_inference.get("mechanism") in ("uncertain", "unknown"):
        if level == CONFIDENCE_HIGH:
            level = CONFIDENCE_MEDIUM
        elif level == CONFIDENCE_MEDIUM:
            level = CONFIDENCE_LOW

    return {
        "confidence_level": level,
        "raw_index": round(raw_index, 2),
        "signal_scores": {
            "verification": round(verification_idx, 2),
            "product_ranker": round(ranker_idx, 2),
            "model_beam": round(model_idx, 2),
            "structural_validity": round(structural_idx, 2),
        },
        "weights": {
            "verification": _WEIGHT_VERIFICATION,
            "product_ranker": _WEIGHT_RANKER,
            "model_beam": _WEIGHT_MODEL,
            "structural_validity": _WEIGHT_STRUCTURAL,
        },
        "uncertainty_indicators": indicators,
        "score_spread": (
            round(score_spread, 2) if score_spread is not None else None
        ),
        "score_spread_indicator": spread_indicator,
        "ranker_source": ranker_source,
        "model_source": model_source,
        "mechanism_inference_level": mech_level,
        "version": CONFIDENCE_VERSION,
        # Explicitly NOT a calibrated probability.
        "calibrated_probability": None,
        "not_a_probability": True,
    }


def confidence_assessment_agent(state: State) -> dict[str, Any]:
    """LangGraph agent node: assess confidence and uncertainty.

    Reads the full workflow state (verification, ranking, model metadata,
    validation results, mechanism inference) and produces a confidence
    assessment.

    Returns a state delta with:
      - confidence_assessment — full assessment dict
      - confidence_level — ordinal level (high/medium/low/uncertain)
      - current_agent — "confidence_assessment"
      - status — "confidence_assessed"
      - warnings — appended warning on failure (never breaks prediction)

    The legacy numeric ``confidence`` state key is intentionally left
    untouched: it holds a model/calibration score, not our ordinal level.
    """
    warnings = list(state.get("warnings", []))

    try:
        result = assess_confidence(state)
    except Exception as error:  # pragma: no cover - defensive boundary
        warning = f"Confidence assessment failed: {type(error).__name__}"
        if warning not in warnings:
            warnings.append(warning)
        result = {
            "confidence_level": CONFIDENCE_UNCERTAIN,
            "raw_index": 0.0,
            "signal_scores": {},
            "weights": {},
            "uncertainty_indicators": [f"assessment_error: {type(error).__name__}"],
            "score_spread": None,
            "score_spread_indicator": None,
            "version": CONFIDENCE_VERSION,
            "calibrated_probability": None,
            "not_a_probability": True,
            "error": type(error).__name__,
        }

    return {
        "confidence_assessment": result,
        "confidence_level": result.get("confidence_level"),
        "current_agent": "confidence_assessment",
        "status": "confidence_assessed",
        "warnings": warnings,
    }
