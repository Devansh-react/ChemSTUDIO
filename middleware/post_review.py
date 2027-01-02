from typing import TypedDict, Literal
from utils.schema import ReactionState as State


MIN_CONFIDENCE_THRESHOLD = 0.60

MAX_PREDICTOR_RETRIES = 3
MAX_VERIFIER_RETRIES = 2


class InterruptDecision(TypedDict):
    interrupt: bool
    mode: Literal[
        "post_prediction",
        "none"
    ]
    reason: str


def require_post_prediction_review(
    state: State,
) -> InterruptDecision:
    """
    Decide whether a human review is required
    after prediction and verification.
    """

    results = state.get("validation_results", {})
    scores = state.get("validation_scores", {})
    retries = state.get("retry_count", {})

    confidence = state.get("confidence")

    predictor_retry = retries.get("predictor", 0)
    verifier_retry = retries.get("verifier", 0)

    # ----------------------------------------
    # No validation available
    # Retry middleware should already handle it
    # ----------------------------------------

    if not results:
        return {
            "interrupt": False,
            "mode": "none",
            "reason": "Validation results unavailable."
        }

    # ----------------------------------------
    # Product validation failed
    # ----------------------------------------

    if (
        not results.get("product_validation", True)
        and predictor_retry >= MAX_PREDICTOR_RETRIES
    ):
        return {
            "interrupt": True,
            "mode": "post_prediction",
            "reason": "product_validation_failed"
        }

    if (
        results.get("correctness_label") == "INCORRECT"
        and results.get("reference_match") == "MISMATCH"
        and predictor_retry >= MAX_PREDICTOR_RETRIES
    ):
        return {
            "interrupt": True,
            "mode": "post_prediction",
            "reason": "trusted_reference_mismatch",
        }

    # ----------------------------------------
    # Low confidence
    # ----------------------------------------

    if (
        confidence is not None
        and confidence < MIN_CONFIDENCE_THRESHOLD
        and predictor_retry >= MAX_PREDICTOR_RETRIES
    ):
        return {
            "interrupt": True,
            "mode": "post_prediction",
            "reason": "low_confidence"
        }

    # ----------------------------------------
    # Context score
    # ----------------------------------------

    context_score = scores.get("context_score")
    if (
        isinstance(context_score, (int, float))
        and not isinstance(context_score, bool)
        and context_score < 0.35
        and verifier_retry >= MAX_VERIFIER_RETRIES
    ):
        return {
            "interrupt": True,
            "mode": "post_prediction",
            "reason": "low_context_score"
        }

    return {
        "interrupt": False,
        "mode": "none",
        "reason": "No human review required."
    }


middleware_post_review = require_post_prediction_review
