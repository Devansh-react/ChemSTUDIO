from dataclasses import dataclass

from utils.schema import ReactionState as State

from tools.chemistry.RDKit_tool import (
    validate_smiles,
)

from tools.verification.Context_verifier import (
    verify_prediction_with_context
)

from tools.verification.mechaism_verifier import (
    validate_mechanism
)


_CANDIDATE_METADATA_KEYS = (
    "candidate_validation",
    "candidates",
    "selected_model_rank",
    "selected_model_score",
    "selected_smiles",
    "selected_canonical_smiles",
)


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
    implies successful candidate validation.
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


@dataclass
class ValidationResults:
    smiles_validation: bool = False
    retrieved_context_validation: bool = False
    mechanism_validation: bool = False


def verifier_agent(state: State):

    validation = ValidationResults()

    context_score = 0.0
    mechanism_score = 0.0

    warnings = list(state.get("warnings", []))

    # ==========================
    # Prediction Validation
    # ==========================
    output = state.get(
        "prediction",
        ""
    )

    if not output:

        return {
            "validation_results": {
                "product_validation": False,
                "retrieved_context_validation": False,
                "mechanism_validation": False
            },
            "validation_scores": {
                "context_score": 0.0,
                "mechanism_score": 0.0
            },
            "status": "verified",
        }

    # ==========================
    # RDKit Validation
    # ==========================
    rdkit_result = validate_smiles(
        output
    )

    validation.smiles_validation = (
        rdkit_result.get(
            "is_valid",
            False
        )
    )

    # ==========================
    # Candidate Validation (ReactionT5v2 path)
    # ==========================
    metadata = state.get("prediction_metadata")
    candidate_passed_valid, candidate_failure_reason = (
        _verify_candidate_prediction(output, metadata, rdkit_result)
    )

    reaction_valid = candidate_passed_valid

    if not reaction_valid:
        reason = candidate_failure_reason or "SMILES validation failed"
        warning = f"Product validation failed: {reason}."
        if warning not in warnings:
            warnings.append(warning)

    # ==========================
    # Context Validation
    # ==========================
    prediction_mechanism = (
        state.get("mechanism")
        or ""
    )

    retrieved_context = state.get(
        "retrieved_context",
        []
    )

    confidence = state.get("confidence")

    raw_score = (
        verify_prediction_with_context(
            prediction_mechanism,
            retrieved_context,
            confidence
        )
    )

    if isinstance(
        raw_score,
        (float, int)
    ):
        context_score = float(
            raw_score
        )

    validation.retrieved_context_validation = (
        context_score >= 0.25
    )

    # ==========================
    # Mechanism Validation
    # ==========================
    reactant = (
        state.get(
            "canonical_smiles"
        )
        or state.get(
            "smiles",
            ""
        )
    )

    conditions = state.get(
        "conditions",
        {}
    )

    raw_mechanism_score = (
        validate_mechanism(
            reactant,
            conditions,
            prediction_mechanism,
            output,
            retrieved_context
        )
    )

    if isinstance(
        raw_mechanism_score,
        (float, int)
    ):
        mechanism_score = float(
            raw_mechanism_score
        )

    validation.mechanism_validation = (
        mechanism_score >= 0.50
    )

    # ==========================
    # Return State Update
    # ==========================
    return {

        "validation_results": {

            "product_validation":
                validation.smiles_validation and reaction_valid,

            "retrieved_context_validation":
                validation.retrieved_context_validation,

            "mechanism_validation":
                validation.mechanism_validation
        },

        "validation_scores": {

            "context_score":
                context_score,

            "mechanism_score":
                mechanism_score
        },

        "warnings": warnings,

        "status": "verified",
    }
