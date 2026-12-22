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
    metadata = state.get("prediction_metadata") or {}
    candidate_validation = metadata.get("candidate_validation") or {}

    # The selected candidate has already passed validate_candidate() in
    # _postprocess_t5v2(). Use that structural validation result instead of
    # validate_reaction_product(), which imposes carbon-count and atom-count
    # restrictions inappropriate across reaction types.
    candidate_passed_valid = not candidate_validation.get(
        "no_valid_candidate", True
    )

    # When candidate validation metadata is not available (legacy mode),
    # fall back to RDKit SMILES validation only.
    if "candidate_validation" not in metadata:
        candidate_passed_valid = validation.smiles_validation

    reaction_valid = candidate_passed_valid

    if not reaction_valid:
        warning = "Product validation failed: no chemically valid candidate."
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
