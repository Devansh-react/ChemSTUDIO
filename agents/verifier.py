import copy
from dataclasses import dataclass
from typing import Any

from utils.schema import ReactionState as State

from tools.chemistry.RDKit_tool import (
    validate_smiles,
)

from tools.verification.Context_verifier import (
    verify_prediction_with_context
)
from tools.verification.product_correctness import (
    classify_product_correctness,
)
from tools.verification.reference_pipeline import resolve_reference_evidence

_CANDIDATE_METADATA_KEYS = (
    "candidate_validation",
    "candidates",
    "selected_model_rank",
    "selected_model_score",
    "selected_smiles",
    "selected_canonical_smiles",
)


def _safe_validate_smiles(smiles: object) -> dict[str, Any]:
    """Validate a SMILES string without allowing verifier exceptions to escape.

    Ranked candidate verification must be able to try the next candidate when
    one candidate is malformed or when RDKit unexpectedly raises. The legacy
    single-prediction path already rejects any non-valid result.
    """
    if not isinstance(smiles, str) or not smiles.strip():
        return {
            "is_valid": False,
            "canonical_smiles": None,
            "validation_error": "missing_or_empty_smiles",
        }
    try:
        result = validate_smiles(smiles)
    except Exception as error:  # pragma: no cover - defensive boundary
        return {
            "is_valid": False,
            "canonical_smiles": None,
            "validation_error": type(error).__name__,
        }
    if not isinstance(result, dict):
        return {
            "is_valid": False,
            "canonical_smiles": None,
            "validation_error": "malformed_validation_result",
        }
    return result


def _validate_candidate_record(
    candidate: Any,
    output: str,
) -> tuple[bool, str | None]:
    """Apply the Phase 2 structural candidate checks to one candidate record.

    This is the per-candidate portion of the original selected-candidate
    verification rules. It does not compare a candidate against the global
    Phase 2 selected-candidate summary because ProductRanker may select a
    different eligible candidate from the same candidate list.
    """
    if not isinstance(candidate, dict):
        return False, "candidate metadata is malformed"
    if candidate.get("chemical_valid") is not True:
        return False, "selected candidate is not chemically valid"
    if candidate.get("rejected") is True or candidate.get("rejection_reason"):
        return False, "selected candidate was rejected"
    if candidate.get("rejected") is not False:
        return False, "selected candidate rejection status is missing"
    if candidate.get("is_duplicate") is True:
        return False, "selected candidate is a duplicate"
    if candidate.get("is_duplicate") is not False:
        return False, "selected candidate duplicate status is missing"
    if candidate.get("duplicate_of_rank") is not None:
        return False, "selected candidate has duplicate metadata"

    structural = candidate.get("validation_results")
    if not isinstance(structural, dict):
        return False, "selected candidate validation details are missing"
    if structural.get("is_valid") is not True:
        return False, "selected candidate failed structural validation"
    if structural.get("smiles_is_valid") is not True:
        return False, "selected candidate failed SMILES validation"
    if structural.get("rdkit_parse_valid") is not True:
        return False, "selected candidate failed RDKit parsing"
    if structural.get("canonicalization_valid") is not True:
        return False, "selected candidate failed canonicalization"
    if structural.get("is_reactant_duplicate") is not False:
        return False, "selected candidate matches a reactant"
    if structural.get("is_empty") is not False:
        return False, "selected candidate SMILES is empty"
    if structural.get("is_malformed") is not False:
        return False, "selected candidate SMILES is malformed"
    reasons = structural.get("reasons")
    if not isinstance(reasons, list):
        return False, "selected candidate validation reasons are missing"
    if reasons:
        return False, "selected candidate has validation errors"

    candidate_canonical = candidate.get("canonical_smiles")
    if not isinstance(candidate_canonical, str) or not candidate_canonical:
        return False, "selected candidate canonical SMILES is missing"
    if structural.get("canonical_smiles") != candidate_canonical:
        return False, "selected candidate structural canonical SMILES is inconsistent"
    if candidate.get("smiles") != output:
        return False, "selected candidate SMILES does not match prediction"
    return True, None


def _verify_candidate_prediction(
    output: str,
    metadata: object,
    rdkit_result: dict,
) -> tuple[bool, str | None]:
    """Verify the final prediction against ReactionT5v2 candidate metadata.

    Returns ``(passed, failure_reason)``. When candidate metadata is present,
    the selected prediction must exist in the candidate list, be chemically
    valid and non-rejected, and have a canonical SMILES that matches the
    prediction itself. Legacy single-product metadata (no candidate fields)
    falls back to RDKit SMILES validation only. Missing/empty metadata never
    implies successful candidate validation. This function is retained for
    legacy compatibility when ProductRanker ranking metadata is absent.
    """
    if not isinstance(metadata, dict) or not metadata:
        return False, "prediction metadata is missing"

    has_candidate_metadata = any(
        key in metadata for key in _CANDIDATE_METADATA_KEYS
    )
    if not has_candidate_metadata:
        # Legacy single-product predictor metadata: only RDKit SMILES
        # validation is available. Require a model marker so a completely
        # missing/opaque metadata payload cannot pass silently.
        if not metadata.get("model"):
            return False, "prediction metadata is incomplete"
        if rdkit_result.get("is_valid") is not True:
            return False, "SMILES validation failed"
        return True, None

    candidate_validation = metadata.get("candidate_validation")
    if not isinstance(candidate_validation, dict):
        return False, "candidate validation metadata is missing"

    if candidate_validation.get("no_valid_candidate") is not False:
        return False, "no chemically valid candidate"

    candidates = metadata.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return False, "candidate metadata is missing"

    selected_rank = candidate_validation.get("selected_model_rank")
    summary_rank = metadata.get("selected_model_rank")
    for rank in (selected_rank, summary_rank):
        if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
            return False, "selected candidate rank is missing or malformed"
    if selected_rank != summary_rank:
        return False, "selected candidate rank metadata is inconsistent"

    matching = [
        candidate
        for candidate in candidates
        if isinstance(candidate, dict)
        and candidate.get("model_rank") == selected_rank
    ]
    if not matching:
        return False, "selected candidate is absent from candidate metadata"
    if len(matching) > 1:
        return False, "selected candidate metadata is ambiguous"

    candidate = matching[0]
    passed, failure_reason = _validate_candidate_record(candidate, output)
    if not passed:
        return False, failure_reason

    candidate_canonical = candidate.get("canonical_smiles")
    if rdkit_result.get("is_valid") is not True:
        return False, "SMILES validation failed"
    if rdkit_result.get("canonical_smiles") != candidate_canonical:
        return (
            False,
            "selected candidate canonical SMILES does not match prediction",
        )

    summary_canonical = candidate_validation.get("selected_canonical_smiles")
    top_canonical = metadata.get("selected_canonical_smiles")
    for canonical in (summary_canonical, top_canonical):
        if not isinstance(canonical, str) or not canonical:
            return False, "selected canonical SMILES metadata is missing"
        if canonical != candidate_canonical:
            return (
                False,
                "selected canonical SMILES metadata does not match prediction",
            )
    summary_smiles = candidate_validation.get("selected_smiles")
    top_smiles = metadata.get("selected_smiles")
    for smiles in (summary_smiles, top_smiles):
        if not isinstance(smiles, str) or not smiles:
            return False, "selected SMILES metadata is missing"
        if smiles != output:
            return False, "selected SMILES metadata does not match prediction"

    return True, None


def _verify_ranked_candidate(
    ranked: Any,
    metadata: Any,
    expected_position: int,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Verify one ProductRanker candidate against source candidate metadata.

    The candidate is checked using the same structural rules as the legacy
    selected-candidate verifier. In addition, the ranked record and the
    original Phase 2 candidate with the same ``model_rank`` must agree, so a
    ranking record cannot invent or silently alter a candidate.
    """
    if not isinstance(ranked, dict):
        return False, "ranked candidate is malformed", None

    rank_position = ranked.get("rank_position")
    if rank_position is not None:
        if (
            isinstance(rank_position, bool)
            or not isinstance(rank_position, int)
            or rank_position < 1
        ):
            return False, "ranked candidate rank_position is malformed", None
        if rank_position != expected_position:
            return (
                False,
                "ranked candidate rank_position does not match ranking order",
                None,
            )

    model_rank = ranked.get("model_rank")
    if (
        isinstance(model_rank, bool)
        or not isinstance(model_rank, int)
        or model_rank < 1
    ):
        return False, "ranked candidate model_rank is missing or malformed", None

    smiles = ranked.get("smiles")
    if not isinstance(smiles, str) or not smiles.strip():
        return False, "ranked candidate SMILES is missing", None

    if not isinstance(metadata, dict) or not metadata:
        return False, "prediction metadata is missing", None

    candidate_validation = metadata.get("candidate_validation")
    if not isinstance(candidate_validation, dict):
        return False, "candidate validation metadata is missing", None
    if candidate_validation.get("no_valid_candidate") is not False:
        return False, "no chemically valid candidate", None

    source_candidates = metadata.get("candidates")
    if not isinstance(source_candidates, list) or not source_candidates:
        return False, "candidate metadata is missing", None

    matching_source = [
        candidate
        for candidate in source_candidates
        if isinstance(candidate, dict)
        and candidate.get("model_rank") == model_rank
    ]
    if not matching_source:
        return False, "ranked candidate is absent from candidate metadata", None
    if len(matching_source) > 1:
        return False, "ranked candidate metadata is ambiguous", None
    source = matching_source[0]

    rdkit_result = _safe_validate_smiles(smiles)

    passed, failure_reason = _validate_candidate_record(ranked, smiles)
    if not passed:
        return False, f"ranked candidate: {failure_reason}", None

    passed, failure_reason = _validate_candidate_record(source, smiles)
    if not passed:
        return False, f"source candidate: {failure_reason}", None

    if source.get("canonical_smiles") != ranked.get("canonical_smiles"):
        return (
            False,
            "ranked candidate canonical SMILES does not match source candidate metadata",
            None,
        )
    for field in ("smiles", "model_score"):
        if field in ranked and source.get(field) != ranked.get(field):
            return (
                False,
                f"ranked candidate {field} does not match source candidate metadata",
                None,
            )

    if rdkit_result.get("is_valid") is not True:
        return False, "SMILES validation failed", None
    if rdkit_result.get("canonical_smiles") != ranked.get("canonical_smiles"):
        return (
            False,
            "ranked candidate canonical SMILES does not match RDKit validation",
            None,
        )

    return True, None, {
        "rdkit_result": rdkit_result,
        "source_candidate": source,
    }


def _ranked_candidate_summary(candidate: Any) -> dict[str, Any] | None:
    if not isinstance(candidate, dict):
        return None
    return {
        "rank_position": candidate.get("rank_position"),
        "model_rank": candidate.get("model_rank"),
        "smiles": candidate.get("smiles"),
        "canonical_smiles": candidate.get("canonical_smiles"),
        "model_score": candidate.get("model_score"),
        "final_score": candidate.get("final_score"),
        "factor_scores": candidate.get("factor_scores"),
        "chemical_valid": candidate.get("chemical_valid"),
        "rejected": candidate.get("rejected"),
        "is_duplicate": candidate.get("is_duplicate"),
    }


def _legacy_selected_candidate_summary(
    metadata: Any,
    prediction: str | None,
) -> dict[str, Any] | None:
    """Return a summary of the Phase 2 selected candidate when available."""
    if not isinstance(metadata, dict) or not isinstance(prediction, str):
        return None
    candidates = metadata.get("candidates")
    selected_rank = metadata.get("selected_model_rank")
    if isinstance(candidates, list):
        matching = [
            candidate
            for candidate in candidates
            if isinstance(candidate, dict)
            and candidate.get("model_rank") == selected_rank
            and candidate.get("smiles") == prediction
        ]
        if len(matching) == 1:
            return _ranked_candidate_summary(matching[0])
    return {
        "rank_position": None,
        "model_rank": selected_rank,
        "smiles": prediction,
        "canonical_smiles": metadata.get("selected_canonical_smiles"),
        "model_score": metadata.get("selected_model_score"),
        "final_score": None,
        "chemical_valid": None,
        "rejected": None,
        "is_duplicate": None,
    }


@dataclass
class ValidationResults:
    smiles_validation: bool = False
    # Mechanism validation is intentionally not part of product verification.
    # Mechanism inference remains a separate advisory workflow stage.
    retrieved_context_validation: bool | None = None
    mechanism_validation: bool | None = None


def verifier_agent(state: State):

    validation = ValidationResults()

    context_score: float | None = None
    mechanism_score: float | None = None

    warnings = list(state.get("warnings", []))

    # ==========================
    # Prediction Validation
    # ==========================
    original_prediction = state.get(
        "prediction",
        ""
    )
    metadata = state.get("prediction_metadata")
    product_ranking = state.get("product_ranking")

    ranking_present = isinstance(product_ranking, dict)
    ranking_candidates = (
        product_ranking.get("candidates")
        if ranking_present
        else None
    )
    source_has_candidates_key = (
        isinstance(metadata, dict) and "candidates" in metadata
    )
    ranked_candidates_supplied = (
        isinstance(ranking_candidates, list)
        and len(ranking_candidates) > 0
    )
    use_product_ranking = ranking_present and (
        ranked_candidates_supplied or source_has_candidates_key
    )

    if not original_prediction:

        correctness = classify_product_correctness(
            state,
            predicted_smiles=original_prediction,
            structural_validation_status="FAIL",
            structural_validation_reason="The predicted product is empty.",
        )

        selection_metadata = {
            "selection_mode": "empty_prediction",
            "selection_source": None,
            "ranking_metadata_present": ranking_present,
            "ranking_version": state.get("product_ranking_version"),
            "ranking_method": state.get("product_ranking_method"),
            "ranked_candidate_count": (
                len(ranking_candidates)
                if isinstance(ranking_candidates, list)
                else 0
            ),
            "candidate_attempts": [],
            "selected_rank_position": None,
            "selected_model_rank": None,
            "selected_smiles": None,
            "selected_canonical_smiles": None,
            "original_prediction": original_prediction,
            "final_prediction": original_prediction,
            "fallback_used": False,
            "fallback_reason": None,
        }
        verification_metadata = {
            "status": "unverified",
            "mode": "empty_prediction",
            "product_validation": False,
            "correctness": correctness,
            "chemical_correctness_status": correctness["correctness_label"].lower(),
            "chemical_correctness_advisory": correctness["correctness_reason"],
            **correctness,
            "fallback_used": False,
            "fallback_reason": None,
            "verification_error": "prediction is empty",
            "original_prediction": original_prediction,
            "final_prediction": original_prediction,
            "selected_rank_position": None,
            "selected_model_rank": None,
            "selected_smiles": None,
            "selected_canonical_smiles": None,
            "candidate_attempts": [],
            "ranking_metadata_present": ranking_present,
            "ranking_version": state.get("product_ranking_version"),
            "ranking_method": state.get("product_ranking_method"),
        }

        return {
            "validation_results": {
                "product_validation": False,
                "retrieved_context_validation": False,
                "mechanism_validation": None,
                "correctness_label": correctness["correctness_label"],
                "structural_validation_status": correctness[
                    "structural_validation_status"
                ],
            },
            "validation_scores": {
                "context_score": 0.0,
                "mechanism_score": None
            },
            "warnings": warnings,
            "status": "unverified",
            "verification_status": "unverified",
            "original_prediction": original_prediction,
            "selected_candidate": None,
            "selection_metadata": selection_metadata,
            "verification_metadata": verification_metadata,
            "correctness_result": correctness,
        }

    selection_attempts: list[dict[str, Any]] = []
    selected_candidate: dict[str, Any] | None = None
    selected_candidate_summary: dict[str, Any] | None = None
    selected_rank_position: int | None = None
    selected_model_rank: int | None = None
    selected_canonical: str | None = None
    untested_ranked_candidates = 0
    fallback_used = False
    fallback_reason: str | None = None
    mode: str
    final_prediction = original_prediction
    rdkit_result = _safe_validate_smiles(original_prediction)
    reaction_valid = False
    verification_error: str | None = None

    if use_product_ranking:
        candidates_for_ranking = (
            ranking_candidates
            if isinstance(ranking_candidates, list)
            else []
        )
        if not ranking_present or not isinstance(ranking_candidates, list):
            fallback_reason = "ranking metadata is missing or malformed"
        elif not candidates_for_ranking:
            fallback_reason = "no eligible ranked candidates"
        else:
            for position, ranked in enumerate(
                candidates_for_ranking, start=1
            ):
                attempt: dict[str, Any] = {
                    "rank_position": (
                        ranked.get("rank_position")
                        if isinstance(ranked, dict)
                        else None
                    ),
                    "model_rank": (
                        ranked.get("model_rank")
                        if isinstance(ranked, dict)
                        else None
                    ),
                    "smiles": (
                        ranked.get("smiles")
                        if isinstance(ranked, dict)
                        else None
                    ),
                    "canonical_smiles": (
                        ranked.get("canonical_smiles")
                        if isinstance(ranked, dict)
                        else None
                    ),
                    "passed": False,
                    "failure_reason": None,
                    "error_type": None,
                }
                try:
                    passed, failure_reason, details = _verify_ranked_candidate(
                        ranked,
                        metadata,
                        position,
                    )
                except Exception as error:  # pragma: no cover - defensive
                    passed = False
                    failure_reason = (
                        f"candidate verification raised {type(error).__name__}"
                    )
                    details = None
                    attempt["error_type"] = type(error).__name__

                if passed and details is not None:
                    attempt["passed"] = True
                    attempt["rank_position"] = position
                    selection_attempts.append(attempt)
                    selected_candidate = copy.deepcopy(ranked)
                    selected_candidate["rank_position"] = position
                    selected_candidate_summary = _ranked_candidate_summary(
                        selected_candidate
                    )
                    selected_rank_position = position
                    selected_model_rank = ranked.get("model_rank")
                    selected_canonical = ranked.get("canonical_smiles")
                    final_prediction = ranked["smiles"]
                    rdkit_result = details["rdkit_result"]
                    reaction_valid = True
                    break

                attempt["failure_reason"] = failure_reason
                selection_attempts.append(attempt)

            untested_ranked_candidates = max(
                0, len(candidates_for_ranking) - len(selection_attempts)
            )
            if selected_candidate is None:
                fallback_reason = fallback_reason or (
                    "no ranked candidate passed verification"
                )

        if selected_candidate is not None:
            mode = "product_ranking"
            verification_status = "verified"
        else:
            mode = "ranked_fallback"
            verification_status = "unverified"
            fallback_used = True
            final_prediction = original_prediction
            rdkit_result = _safe_validate_smiles(original_prediction)
            reaction_valid = False
            verification_error = fallback_reason
            warning = (
                "Product validation failed: "
                f"{fallback_reason or 'ranked verification failed'}."
            )
            if original_prediction:
                warning = warning[:-1] + (
                    "; preserved original prediction as unverified fallback."
                )
            if warning not in warnings:
                warnings.append(warning)
    else:
        # Legacy compatibility: no usable ProductRanker ranking metadata
        # (including the API fake-predictor path with legacy metadata). Keep
        # the original prediction and apply the existing verifier rules.
        mode = "legacy_verification"
        verification_status = "unverified"
        final_prediction = original_prediction
        rdkit_result = _safe_validate_smiles(original_prediction)
        passed, failure_reason = _verify_candidate_prediction(
            original_prediction,
            metadata,
            rdkit_result,
        )
        reaction_valid = bool(passed)
        if passed:
            verification_status = "verified"
            selected_candidate_summary = (
                _legacy_selected_candidate_summary(
                    metadata, original_prediction
                )
            )
            if selected_candidate_summary is not None:
                selected_candidate = copy.deepcopy(selected_candidate_summary)
                selected_model_rank = selected_candidate_summary.get(
                    "model_rank"
                )
                selected_canonical = selected_candidate_summary.get(
                    "canonical_smiles"
                )
            else:
                metadata_dict = metadata if isinstance(metadata, dict) else {}
                selected_model_rank = metadata_dict.get(
                    "selected_model_rank"
                )
                selected_canonical = (
                    rdkit_result.get("canonical_smiles")
                    if rdkit_result.get("is_valid") is True
                    else None
                )
        else:
            verification_error = failure_reason
            warning = (
                "Product validation failed: "
                f"{failure_reason or 'SMILES validation failed'}."
            )
            if warning not in warnings:
                warnings.append(warning)

        selection_attempts.append({
            "rank_position": None,
            "model_rank": (
                metadata.get("selected_model_rank")
                if isinstance(metadata, dict)
                else None
            ),
            "smiles": original_prediction,
            "canonical_smiles": (
                selected_canonical if passed else None
            ),
            "passed": bool(passed),
            "failure_reason": failure_reason,
            "error_type": None,
        })

    validation.smiles_validation = bool(
        rdkit_result.get("is_valid") is True
    )

    # ==========================
    # Context Validation
    # ==========================
    output = final_prediction

    raw_mechanism = state.get("mechanism")
    mechanism_supplied = (
        isinstance(raw_mechanism, str) and bool(raw_mechanism.strip())
    )
    prediction_mechanism = raw_mechanism if mechanism_supplied else ""

    retrieved_context = state.get(
        "retrieved_context",
        []
    )

    confidence = state.get("confidence")

    context_validation_status = "not_applicable"
    context_validation_advisory: str | None = (
        None
        if mechanism_supplied
        else (
            "Mechanism was not supplied; retrieved-context validation is "
            "advisory and was not run."
        )
    )
    if mechanism_supplied:
        raw_score = (
            verify_prediction_with_context(
                prediction_mechanism,
                retrieved_context,
                confidence
            )
        )
        if isinstance(raw_score, (float, int)):
            context_score = float(raw_score)
            validation.retrieved_context_validation = context_score >= 0.25
            context_validation_status = (
                "passed"
                if validation.retrieved_context_validation
                else "failed"
            )
        else:
            context_validation_status = "unavailable"
            context_validation_advisory = (
                "LLM context validation was unavailable; no context score "
                "was used as evidence of correctness."
            )

    # Mechanism validation was removed from product verification. The
    # deterministic mechanism_inference agent remains available as separate
    # advisory metadata and never gates product selection or verification.
    mechanism_validation_status = "not_applicable"
    mechanism_validation_advisory = (
        "Mechanism validation is not part of product verification; use "
        "mechanism_inference for advisory classification."
    )

    product_validation = bool(
        verification_status == "verified"
        and validation.smiles_validation
        and reaction_valid
    )

    if not validation.smiles_validation:
        structural_status = "FAIL"
        structural_reason = "The predicted product failed SMILES/RDKit validation."
    elif product_validation:
        structural_status = "PASS"
        structural_reason = None
    elif selected_candidate is not None:
        structural_status = "FAIL"
        structural_reason = (
            verification_error or "The selected candidate failed structural validation."
        )
    else:
        structural_status = "UNKNOWN"
        structural_reason = (
            verification_error
            or "Structural validation output was unavailable."
        )

    reference_update = resolve_reference_evidence(
        state,
        predicted_product_smiles=final_prediction,
    )
    correctness_state = {**state, **reference_update}
    correctness = classify_product_correctness(
        correctness_state,
        predicted_smiles=final_prediction,
        structural_validation_status=structural_status,
        structural_validation_reason=structural_reason,
    )

    selection_metadata = {
        "selection_mode": mode,
        "selection_source": (
            "product_ranking"
            if mode == "product_ranking"
            else "original_prediction"
        ),
        "ranking_metadata_present": ranking_present,
        "ranking_version": (
            state.get("product_ranking_version")
            or (
                product_ranking.get("ranking_version")
                if isinstance(product_ranking, dict)
                else None
            )
        ),
        "ranking_method": (
            state.get("product_ranking_method")
            or (
                product_ranking.get("ranking_method")
                if isinstance(product_ranking, dict)
                else None
            )
        ),
        "ranked_candidate_count": (
            len(ranking_candidates)
            if isinstance(ranking_candidates, list)
            else 0
        ),
        "candidate_attempts": selection_attempts,
        "untested_ranked_candidates": untested_ranked_candidates,
        "selected_rank_position": selected_rank_position,
        "selected_model_rank": selected_model_rank,
        "selected_smiles": (
            final_prediction if verification_status == "verified" else None
        ),
        "selected_canonical_smiles": (
            selected_canonical if verification_status == "verified" else None
        ),
        "original_prediction": original_prediction,
        "final_prediction": final_prediction,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
    }

    validation_results = {
        "product_validation": product_validation,
        "retrieved_context_validation": (
            validation.retrieved_context_validation
        ),
        "mechanism_validation": validation.mechanism_validation,
        "correctness_label": correctness["correctness_label"],
        "structural_validation_status": correctness[
            "structural_validation_status"
        ],
        "reference_available": correctness["reference_available"],
        "reference_match": correctness["reference_match"],
    }
    validation_scores = {
        "context_score": context_score,
        "mechanism_score": mechanism_score,
    }

    verification_metadata = {
        "status": verification_status,
        "mode": mode,
        "product_validation": product_validation,
        "correctness": correctness,
        "chemical_correctness_status": correctness["correctness_label"].lower(),
        "chemical_correctness_advisory": correctness["correctness_reason"],
        **correctness,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "verification_error": verification_error,
        "original_prediction": original_prediction,
        "final_prediction": final_prediction,
        "selected_rank_position": selected_rank_position,
        "selected_model_rank": selected_model_rank,
        "selected_smiles": (
            final_prediction if verification_status == "verified" else None
        ),
        "selected_canonical_smiles": (
            selected_canonical if verification_status == "verified" else None
        ),
        "candidate_attempts": selection_attempts,
        "ranking_metadata_present": ranking_present,
        "ranking_version": selection_metadata["ranking_version"],
        "ranking_method": selection_metadata["ranking_method"],
        "mechanism_validation_status": mechanism_validation_status,
        "mechanism_validation_advisory": mechanism_validation_advisory,
        "retrieved_context_validation_status": context_validation_status,
        "retrieved_context_validation_advisory": context_validation_advisory,
        "reference_evidence": reference_update["reference_evidence"],
        "reference_evidence_extraction": reference_update[
            "reference_evidence_extraction"
        ],
        "reference_evidence_judgements": reference_update[
            "reference_evidence_judgements"
        ],
    }

    # ==========================
    # Return State Update
    # ==========================
    return {

        "prediction": final_prediction,

        "validation_results": validation_results,

        "validation_scores": validation_scores,

        "warnings": warnings,

        "status": (
            "verified" if verification_status == "verified" else "unverified"
        ),

        "verification_status": verification_status,

        "original_prediction": original_prediction,

        "selected_candidate": (
            selected_candidate if verification_status == "verified" else None
        ),

        "selection_metadata": selection_metadata,

        "verification_metadata": verification_metadata,
        "correctness_result": correctness,
        "reference_evidence": reference_update["reference_evidence"],
        "reference_evidence_extraction": reference_update[
            "reference_evidence_extraction"
        ],
        "reference_evidence_judgements": reference_update[
            "reference_evidence_judgements"
        ],
    }
