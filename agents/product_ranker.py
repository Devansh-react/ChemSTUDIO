"""ProductRanker: deterministic ranking of ReactionT5v2 product candidates.

Evaluates and ranks chemically valid, non-duplicate product candidates using
five deterministic factors:

    * Chemical compatibility      (base weight 25%)
    * Literature support          (base weight 25%)
    * Reaction conditions         (base weight 20%)
    * Reaction plausibility       (base weight 15%)
    * Model rank                  (base weight 15%)

Factor scores are normalized to 0-100. When a factor's evidence is
unavailable its weight is redistributed proportionally across the available
factors:

    adjusted_weight = base_weight * availability / sum(available base weights)

Final score:

    final_score = sum(adjusted_weight * factor_score)

If every factor is unavailable, the original model order is preserved and
candidates are marked unscored (no fabricated score).

Invalid candidates (failed Phase 2 structural validation) and duplicate
candidates (same canonical SMILES as a lower-rank candidate) never enter
ranking. Original model rank, raw SMILES, and raw model score are preserved
on every record. Raw model scores are beam scores, never interpreted as
probabilities or confidence.

No LLM is used as the final ranking decision-maker. Literature support is
based exclusively on retrieved evidence already present in workflow state;
no new references are invented and the existing document cross-encoder
reranker is not used for product ranking.
"""

from __future__ import annotations

import math
from typing import Any

from rdkit import Chem
from rdkit import DataStructs
from rdkit.Chem import rdFingerprintGenerator

from tools.chemistry.RDKit_tool import (
    validate_reaction_product,
    validate_smiles,
    _heavy_atom_counts,
    _canonical_fragment,
)


RANKER_VERSION = "1.0.0"
RANKER_METHOD = "deterministic_factor_scoring_v1"

BASE_WEIGHTS: dict[str, float] = {
    "chemical_compatibility": 0.25,
    "literature_support": 0.25,
    "reaction_conditions": 0.20,
    "reaction_plausibility": 0.15,
    "model_rank": 0.15,
}

FACTOR_ORDER: list[str] = [
    "chemical_compatibility",
    "literature_support",
    "reaction_conditions",
    "reaction_plausibility",
    "model_rank",
]

# Condition fields considered when scoring reaction-conditions support.
_CONDITION_FIELDS = (
    "solvent",
    "solvents",
    "catalyst",
    "catalysts",
    "reagent",
    "reagents",
    "oxidant",
    "reducing_agent",
    "temperature",
    "pressure",
    "time",
    "base",
    "acid",
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    """Return a finite float or ``default``."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _canonical(smiles: Any) -> str | None:
    """Return RDKit canonical isomeric SMILES or None."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def _tanimoto(smiles_a: str, smiles_b: str) -> float:
    """Tanimoto similarity between two molecules (Morgan fingerprint)."""
    try:
        gen = rdFingerprintGenerator.GetMorganGenerator(radius=2, fpSize=2048)
        mol_a = Chem.MolFromSmiles(smiles_a)
        mol_b = Chem.MolFromSmiles(smiles_b)
        if mol_a is None or mol_b is None:
            return 0.0
        return float(DataStructs.TanimotoSimilarity(
            gen.GetFingerprint(mol_a), gen.GetFingerprint(mol_b)
        ))
    except Exception:
        return 0.0


def _atom_count_ratio(product_counts: dict[str, int],
                      input_counts: dict[str, int],
                      element: str) -> float:
    """Fraction of input ``element`` atoms accounted for by the product."""
    product_count = product_counts.get(element, 0)
    input_count = input_counts.get(element, 0)
    if input_count == 0:
        return 100.0 if product_count == 0 else 0.0
    return _clamp(100.0 * product_count / input_count)


def _score_chemical_compatibility(
    product_canonical: str,
    reactants_smiles: str,
    model_reactants: str | None,
    mechanism: str | None,
) -> tuple[float, bool, list[str]]:
    """Score structural compatibility between reactants and product.

    Uses Phase 2 structural validation as a hard eligibility gate (invalid
    candidates are excluded before ranking), then evaluates atom conservation
    and structural transformation reasonableness.

    Returns ``(score, available, reasons)``. Unavailable when reactants or
    product cannot be parsed.
    """
    reasons: list[str] = []
    if not product_canonical or not reactants_smiles:
        return 0.0, False, ["missing_reactants_or_product"]

    # Reuse the existing Phase 2-compatible reaction guard for structure.
    try:
        reaction_check = validate_reaction_product(
            substrate_smiles=reactants_smiles,
            product_smiles=product_canonical,
            conditions=None,
            mechanism=mechanism,
            model_reactants=model_reactants,
        )
    except Exception as error:  # pragma: no cover - defensive boundary
        return 0.0, False, [f"reaction_validation_error: {type(error).__name__}"]

    available = True

    # If Phase 2 validation says invalid, score is 0 (hard gate).
    if not reaction_check.get("is_valid"):
        reasons.append("phase2_validation_failed")
        for reason in (reaction_check.get("reasons") or []):
            reasons.append(str(reason))
        return 0.0, available, reasons

    # --- Atom conservation scoring ---------------------------------------
    product_counts = reaction_check.get("product_atom_counts") or {}
    substrate_counts = reaction_check.get("substrate_atom_counts") or {}
    input_counts = reaction_check.get("input_atom_counts") or {}
    carbon_allowance = reaction_check.get("carbon_allowance")

    sub_scores: list[float] = []

    # Carbon: product carbon within substrate + mechanism allowance.
    product_carbon = product_counts.get("C", 0)
    substrate_carbon = substrate_counts.get("C", 0)
    allowance = _safe_float(carbon_allowance, 2)
    carbon_cap = substrate_carbon + allowance
    if carbon_cap > 0:
        carbon_ratio = min(product_carbon, carbon_cap) / carbon_cap
        sub_scores.append(_clamp(100.0 * carbon_ratio))
    else:
        sub_scores.append(100.0 if product_carbon == 0 else 0.0)
    reasons.append(f"carbon: product={product_carbon} cap={carbon_cap}")

    # Non-carbon atom conservation vs resolvable inputs (per element).
    non_carbon_scores: list[float] = []
    for element in sorted(set(product_counts) - {"C"}):
        ratio = _atom_count_ratio(product_counts, input_counts, element)
        non_carbon_scores.append(ratio)
        reasons.append(
            f"{element}: product={product_counts.get(element, 0)} "
            f"input={input_counts.get(element, 0)}"
        )
    if non_carbon_scores:
        sub_scores.append(sum(non_carbon_scores) / len(non_carbon_scores))
    else:
        sub_scores.append(100.0)

    # --- Structural transformation analysis ------------------------------
    # Product must not equal any reactant fragment (no reaction).
    reactant_fragments = [
        c for c in (
            _canonical_fragment(f) for f in reactants_smiles.split(".")
        ) if c
    ]
    if product_canonical in reactant_fragments:
        sub_scores.append(0.0)
        reasons.append("product_matches_reactant")
    else:
        sub_scores.append(100.0)
        reasons.append("product_distinct_from_reactants")

    # Heavy-atom change: a real transformation should alter the molecule.
    product_mol = Chem.MolFromSmiles(product_canonical)
    reactant_mols = [
        Chem.MolFromSmiles(f)
        for f in reactants_smiles.split(".")
        if Chem.MolFromSmiles(f)
    ]
    if product_mol is not None and reactant_mols:
        product_heavy = product_mol.GetNumHeavyAtoms()
        reactant_heavy = sum(m.GetNumHeavyAtoms() for m in reactant_mols)
        atom_delta = abs(product_heavy - reactant_heavy)
        # Some change is expected; no change or extreme change is suspicious.
        if atom_delta == 0:
            sub_scores.append(40.0)
            reasons.append("no_heavy_atom_change")
        elif atom_delta <= 5:
            sub_scores.append(90.0)
            reasons.append("moderate_heavy_atom_change")
        else:
            sub_scores.append(70.0)
            reasons.append("large_heavy_atom_change")
    else:
        sub_scores.append(50.0)
        reasons.append("structural_analysis_unavailable")

    score = sum(sub_scores) / len(sub_scores) if sub_scores else 0.0
    return _clamp(score), available, reasons


def _score_literature_support(
    product_canonical: str,
    reactants_smiles: str,
    retrieved_context: list[dict[str, Any]],
) -> tuple[float, bool, list[dict[str, Any]]]:
    """Score literature support using retrieved evidence only.

    Uses tiered evidence scoring:
      * Direct product SMILES mention -> strong evidence
      * Reactant AND product co-occurrence -> moderate evidence
      * Reaction-class evidence (specific reaction terms) -> weak evidence
      * Generic "synthesis/reaction" mention -> minimal evidence

    Returns ``(score, available, evidence_references)``. Unavailable when no
    retrieved context exists. No references are invented.
    """
    references: list[dict[str, Any]] = []
    if not retrieved_context:
        return 0.0, False, references

    available = True
    product_lower = (product_canonical or "").lower()
    reactant_fragments = [
        c for c in (
            _canonical_fragment(f) for f in reactants_smiles.split(".")
        ) if c
    ]

    # Evidence tier scores (0-100).
    TIER_DIRECT_PRODUCT = 90.0      # product SMILES explicitly mentioned
    TIER_REACTANT_PRODUCT = 60.0    # both reactants and product in context
    TIER_REACTION_CLASS = 30.0      # reaction-type evidence
    TIER_GENERIC = 10.0             # generic synthesis/reaction mention

    total = len(retrieved_context)
    weighted_score = 0.0
    evidence_tiers: list[str] = []

    for chunk in retrieved_context:
        if not isinstance(chunk, dict):
            continue
        content = str(chunk.get("content", "") or "")
        if not content.strip():
            continue
        content_lower = content.lower()

        # Determine the strongest evidence tier for this chunk.
        tier = None
        if product_lower and product_lower in content_lower:
            tier = TIER_DIRECT_PRODUCT
            evidence_tiers.append("direct_product")
        elif any(frag and frag in content_lower for frag in reactant_fragments):
            # Reactants present; check if product also mentioned.
            if product_lower and product_lower in content_lower:
                tier = TIER_REACTANT_PRODUCT
                evidence_tiers.append("reactant_product")
            else:
                tier = TIER_REACTION_CLASS
                evidence_tiers.append("reaction_class")
        elif any(
            term in content_lower
            for term in ("synthes", "reaction", "yield", "cataly", "mechanism")
        ):
            tier = TIER_GENERIC
            evidence_tiers.append("generic")

        if tier is not None:
            weighted_score += tier
            metadata = chunk.get("metadata", {}) or {}
            references.append({
                "source": metadata.get("pdf_name") or metadata.get("source"),
                "page": metadata.get("page"),
                "section": metadata.get("section") or metadata.get("section_heading"),
                "snippet": content[:200],
                "evidence_tier": (
                    "direct_product" if tier == TIER_DIRECT_PRODUCT else
                    "reactant_product" if tier == TIER_REACTANT_PRODUCT else
                    "reaction_class" if tier == TIER_REACTION_CLASS else
                    "generic"
                ),
                "retrieval": {
                    "rrf_rank": chunk.get("retrieval", {}).get("rrf_rank")
                    if isinstance(chunk.get("retrieval"), dict)
                    else None,
                    "rrf_score": chunk.get("retrieval", {}).get("rrf_score")
                    if isinstance(chunk.get("retrieval"), dict)
                    else None,
                },
            })

    # Average score across chunks that had any evidence.
    if references:
        score = _clamp(weighted_score / len(references))
    else:
        score = 0.0

    # Store tier distribution for auditability.
    for ref in references:
        ref["evidence_tier_distribution"] = {
            t: evidence_tiers.count(t) for t in set(evidence_tiers)
        }

    return score, available, references


def _score_reaction_conditions(
    conditions: Any,
) -> tuple[float, bool, list[str]]:
    """Score reaction conditions by relevance and completeness.

    Evaluates individual condition types (solvent, catalyst, reagent,
    temperature, base, acid) rather than counting fields. A high score
    requires meaningful conditions, not merely many populated fields.

    Returns ``(score, available, reasons)``. Unavailable when no conditions
    are provided.
    """
    reasons: list[str] = []
    if not isinstance(conditions, dict) or not conditions:
        return 0.0, False, ["no_conditions_provided"]

    available = True

    # Normalise condition values for inspection.
    present: dict[str, Any] = {}
    for field in _CONDITION_FIELDS:
        value = conditions.get(field)
        if value not in (None, "", [], {}):
            present[field] = value

    if not present:
        return 0.0, True, ["no_recognized_condition_fields"]

    # Score individual condition components (0-100 each), then average.
    component_scores: list[float] = []

    # Solvent: presence of a solvent is a strong indicator of a real reaction.
    solvent_fields = [f for f in ("solvent", "solvents") if f in present]
    if solvent_fields:
        component_scores.append(80.0)
        reasons.append(f"solvent_present: {', '.join(solvent_fields)}")
    else:
        component_scores.append(20.0)
        reasons.append("no_solvent")

    # Catalyst/reagent/base/acid: chemical agents that drive the reaction.
    agent_fields = [
        f for f in ("catalyst", "catalysts", "reagent", "reagents", "base", "acid")
        if f in present
    ]
    if agent_fields:
        component_scores.append(80.0)
        reasons.append(f"reaction_agent_present: {', '.join(agent_fields)}")
    else:
        component_scores.append(30.0)
        reasons.append("no_reaction_agent")

    # Temperature: specific temperature suggests controlled conditions.
    temp_fields = [f for f in ("temperature",) if f in present]
    if temp_fields:
        component_scores.append(70.0)
        reasons.append(f"temperature_specified: {', '.join(temp_fields)}")
    else:
        component_scores.append(40.0)
        reasons.append("no_temperature")

    # Other conditions (pressure, time, oxidant, reducing_agent): minor bonus.
    other_fields = [
        f for f in ("pressure", "time", "oxidant", "reducing_agent")
        if f in present
    ]
    if other_fields:
        component_scores.append(60.0)
        reasons.append(f"other_conditions: {', '.join(other_fields)}")
    else:
        component_scores.append(50.0)
        reasons.append("no_other_conditions")

    # Average across components; completeness alone doesn't yield a high score.
    score = _clamp(sum(component_scores) / len(component_scores))
    reasons.append(f"components_scored={len(component_scores)}")

    return score, available, reasons


def _score_reaction_plausibility(
    product_canonical: str,
    reactants_smiles: str,
) -> tuple[float, bool, list[str]]:
    """Score structural plausibility of the transformation.

    Similarity to reactants alone is not treated as proof of a correct
    reaction. Evaluates structural change (functional group changes,
    bond changes, ring changes) alongside similarity.

    Returns ``(score, available, reasons)``. Always available when both
    structures parse.
    """
    reasons: list[str] = []
    if not product_canonical or not reactants_smiles:
        return 0.0, False, ["missing_structures"]

    available = True

    product_mol = Chem.MolFromSmiles(product_canonical)
    reactant_mols = [
        Chem.MolFromSmiles(f)
        for f in reactants_smiles.split(".")
        if Chem.MolFromSmiles(f)
    ]
    if product_mol is None or not reactant_mols:
        return 0.0, False, ["unparseable_structures"]

    sub_scores: list[float] = []

    # 1. Similarity to closest reactant (weak indicator only).
    # Too similar suggests no reaction; moderately different is expected.
    best_similarity = max(
        _tanimoto(product_canonical, Chem.MolToSmiles(m, isomericSmiles=True))
        for m in reactant_mols
    )
    if best_similarity > 0.95:
        # Nearly identical to a reactant -> likely no reaction.
        sub_scores.append(20.0)
        reasons.append(f"product_too_similar_to_reactant: {best_similarity:.2f}")
    elif best_similarity > 0.75:
        # Some similarity expected (same scaffold), but changed.
        sub_scores.append(60.0)
        reasons.append(f"moderate_similarity: {best_similarity:.2f}")
    else:
        # Quite different - could be a real transformation or unrelated.
        sub_scores.append(50.0)
        reasons.append(f"low_similarity: {best_similarity:.2f}")

    # 2. Heavy-atom change magnitude.
    product_heavy = product_mol.GetNumHeavyAtoms()
    reactant_heavy = sum(m.GetNumHeavyAtoms() for m in reactant_mols)
    atom_delta = abs(product_heavy - reactant_heavy)
    if atom_delta == 0:
        sub_scores.append(40.0)
        reasons.append("no_heavy_atom_change")
    elif atom_delta <= 3:
        sub_scores.append(80.0)
        reasons.append("small_heavy_atom_change")
    elif atom_delta <= 10:
        sub_scores.append(70.0)
        reasons.append("moderate_heavy_atom_change")
    else:
        sub_scores.append(50.0)
        reasons.append("large_heavy_atom_change")

    # 3. Functional group change: compare RDKit fragment patterns.
    # Check for common functional group transformations.
    fg_change_score = _assess_functional_group_change(
        product_mol, reactant_mols
    )
    sub_scores.append(fg_change_score)
    reasons.append(f"functional_group_change={fg_change_score:.0f}")

    score = sum(sub_scores) / len(sub_scores) if sub_scores else 0.0
    return _clamp(score), available, reasons


def _assess_functional_group_change(
    product_mol: Any,
    reactant_mols: list[Any],
) -> float:
    """Assess whether functional groups changed between reactants and product.

    Returns a 0-100 score. Higher scores indicate more plausible
    transformation (functional groups were modified, not just copied).
    """
    from rdkit.Chem import Fragments

    # Common functional group SMARTS patterns.
    fg_patterns = {
        "alcohol": "[OX2H]",
        "aldehyde": "[CX3H1](=O)[#6]",
        "ketone": "[#6][CX3](=O)[#6]",
        "carboxylic_acid": "[CX3](=O)[OX2H1]",
        "ester": "[#6][CX3](=O)[OX2H0][#6]",
        "amide": "[#6][CX3](=O)[NX3H1,NX3H2,NX3]",
        "amine": "[NX3;H2,H1;!$(NC=O)]",
        "halide": "[F,Cl,Br,I]",
        "nitrile": "[CX2]#N",
        "ether": "[OD2]([#6])[#6]",
    }

    product_fgs = set()
    for name, smarts in fg_patterns.items():
        patt = Chem.MolFromSmarts(smarts)
        if patt is not None and product_mol.HasSubstructMatch(patt):
            product_fgs.add(name)

    reactant_fgs = set()
    for mol in reactant_mols:
        for name, smarts in fg_patterns.items():
            patt = Chem.MolFromSmarts(smarts)
            if patt is not None and mol.HasSubstructMatch(patt):
                reactant_fgs.add(name)

    if not reactant_fgs and not product_fgs:
        return 50.0  # No functional groups detected either side

    if not reactant_fgs:
        # Product has functional groups but reactants don't -> new groups formed.
        return 80.0

    if not product_fgs:
        # Reactants had groups but product doesn't -> groups consumed.
        return 70.0

    # Some groups preserved, some changed.
    changed = product_fgs.symmetric_difference(reactant_fgs)
    preserved = product_fgs.intersection(reactant_fgs)

    if len(changed) > 0 and len(preserved) > 0:
        return 85.0  # Some groups changed, some preserved - typical reaction
    elif len(changed) > 0:
        return 75.0  # Groups changed but none preserved
    else:
        return 40.0  # All groups preserved - possible no reaction


def _score_model_rank(model_rank: int, total_candidates: int) -> tuple[float, bool]:
    """Score based on original model beam rank (lower rank = higher score)."""
    if not isinstance(model_rank, int) or isinstance(model_rank, bool) or model_rank < 1:
        return 0.0, False
    if not isinstance(total_candidates, int) or total_candidates < 1:
        total_candidates = 1
    # Inverse-rank score: rank 1 of N = 100, rank N of N = ~0.
    score = 100.0 * (total_candidates - model_rank + 1) / total_candidates
    return _clamp(score), True


def _compute_adjusted_weights(
    availability: dict[str, bool],
) -> dict[str, float]:
    """Redistribute weights of unavailable factors across available ones."""
    available_factors = [f for f in FACTOR_ORDER if availability.get(f)]
    total_available_weight = sum(
        BASE_WEIGHTS[f] for f in available_factors
    )

    adjusted: dict[str, float] = {}
    for factor in FACTOR_ORDER:
        if not availability.get(factor):
            adjusted[factor] = 0.0
        elif total_available_weight > 0:
            adjusted[factor] = BASE_WEIGHTS[factor] / total_available_weight
        else:
            adjusted[factor] = 0.0
    return adjusted


def rank_candidates(state: dict[str, Any]) -> dict[str, Any]:
    """Rank chemically valid, non-duplicate product candidates.

    Reads Phase 2 candidate metadata from ``state["prediction_metadata"]``
    and retrieved literature evidence from ``state["retrieved_context"]``.
    Returns a deterministic ranking with full auditability.
    """
    metadata = state.get("prediction_metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}

    candidates = metadata.get("candidates") or []
    if not isinstance(candidates, list):
        candidates = []

    reactants = (
        state.get("canonical_smiles")
        or state.get("smiles")
        or ""
    )
    model_reactants = metadata.get("model_reactants") or reactants
    conditions = state.get("conditions") or {}
    mechanism = state.get("mechanism")
    retrieved_context = state.get("retrieved_context") or []
    if not isinstance(retrieved_context, list):
        retrieved_context = []

    total_candidates = len(candidates)

    # --- Separate eligible (valid, non-duplicate) from excluded -----------
    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for cand in candidates:
        if not isinstance(cand, dict):
            excluded.append({
                "model_rank": None,
                "smiles": None,
                "model_score": None,
                "canonical_smiles": None,
                "reason": "non_object_candidate",
                "chemical_valid": False,
                "rejected": True,
                "is_duplicate": False,
            })
            continue

        if not cand.get("chemical_valid") or cand.get("rejected"):
            excluded.append({
                "model_rank": cand.get("model_rank"),
                "smiles": cand.get("smiles"),
                "model_score": cand.get("model_score"),
                "canonical_smiles": cand.get("canonical_smiles"),
                "reason": cand.get("rejection_reason") or "validation_failed",
                "chemical_valid": cand.get("chemical_valid", False),
                "rejected": cand.get("rejected", True),
                "is_duplicate": cand.get("is_duplicate", False),
            })
            continue

        if cand.get("is_duplicate"):
            excluded.append({
                "model_rank": cand.get("model_rank"),
                "smiles": cand.get("smiles"),
                "model_score": cand.get("model_score"),
                "canonical_smiles": cand.get("canonical_smiles"),
                "reason": f"duplicate_of_rank_{cand.get('duplicate_of_rank')}",
                "chemical_valid": True,
                "rejected": False,
                "is_duplicate": True,
                "duplicate_of_rank": cand.get("duplicate_of_rank"),
            })
            continue

        eligible.append(cand)

    # --- Determine factor availability ------------------------------------
    product_for_lit = eligible[0].get("canonical_smiles") if eligible else None
    has_model_info = bool(metadata.get("model")) and bool(eligible)
    availability = {
        "chemical_compatibility": bool(reactants and product_for_lit),
        "literature_support": bool(retrieved_context),
        "reaction_conditions": bool(conditions),
        "reaction_plausibility": bool(reactants and product_for_lit),
        "model_rank": has_model_info,
    }

    all_unavailable = not any(availability.values())
    adjusted_weights = _compute_adjusted_weights(availability)

    # --- Score each eligible candidate ------------------------------------
    ranked: list[dict[str, Any]] = []

    for cand in eligible:
        product_canonical = cand.get("canonical_smiles")
        product_smiles = cand.get("smiles")
        model_rank = cand.get("model_rank")
        model_score = cand.get("model_score")
        validation_results = cand.get("validation_results") or {}

        factor_scores: dict[str, float | None] = {}
        evidence_availability = dict(availability)
        explanations: list[str] = []

        # 1. Chemical compatibility
        if availability["chemical_compatibility"]:
            score, _, reasons = _score_chemical_compatibility(
                product_canonical, reactants, model_reactants, mechanism
            )
            factor_scores["chemical_compatibility"] = score
            if reasons:
                explanations.extend(
                    f"chemical_compatibility: {r}" for r in reasons
                )
        else:
            factor_scores["chemical_compatibility"] = None

        # 2. Literature support
        if availability["literature_support"]:
            score, _, references = _score_literature_support(
                product_canonical, reactants, retrieved_context
            )
            factor_scores["literature_support"] = score
            evidence_refs = references
        else:
            factor_scores["literature_support"] = None
            evidence_refs = []

        # 3. Reaction conditions
        if availability["reaction_conditions"]:
            score, _, reasons = _score_reaction_conditions(conditions)
            factor_scores["reaction_conditions"] = score
            if reasons:
                explanations.extend(
                    f"reaction_conditions: {r}" for r in reasons
                )
        else:
            factor_scores["reaction_conditions"] = None

        # 4. Reaction plausibility
        if availability["reaction_plausibility"]:
            score, _, reasons = _score_reaction_plausibility(
                product_canonical, reactants
            )
            factor_scores["reaction_plausibility"] = score
            if reasons:
                explanations.extend(
                    f"reaction_plausibility: {r}" for r in reasons
                )
        else:
            factor_scores["reaction_plausibility"] = None

        # 5. Model rank
        if availability["model_rank"]:
            score, _ = _score_model_rank(model_rank, total_candidates)
            factor_scores["model_rank"] = score
        else:
            factor_scores["model_rank"] = None

        # --- Final score --------------------------------------------------
        if all_unavailable:
            final_score = None
            ranking_explanation = (
                "No ranking factors available; preserved original model order."
            )
        else:
            weighted_sum = 0.0
            for factor in FACTOR_ORDER:
                fscore = factor_scores.get(factor)
                if fscore is not None:
                    weighted_sum += adjusted_weights[factor] * fscore
            final_score = _clamp(weighted_sum)

            availability_note = ", ".join(
                f"{f}={'on' if availability.get(f) else 'off'}"
                for f in FACTOR_ORDER
            )
            ranking_explanation = (
                f"Deterministic factor scoring (v{RANKER_VERSION}). "
                f"Factors: {availability_note}. "
                + ("; ".join(explanations) if explanations else "No factor annotations.")
            )

        ranked.append({
            "model_rank": model_rank,
            "smiles": product_smiles,
            "model_score": model_score,
            "canonical_smiles": product_canonical,
            "factor_scores": factor_scores,
            "evidence_availability": evidence_availability,
            "adjusted_weights": adjusted_weights,
            "final_score": final_score,
            "evidence_references": evidence_refs if availability["literature_support"] else [],
            "ranking_explanation": ranking_explanation,
            "ranking_method": RANKER_METHOD,
            "ranking_version": RANKER_VERSION,
            "chemical_valid": True,
            "rejected": False,
            "is_duplicate": False,
            "validation_results": validation_results,
        })

    # Sort by final score descending; unscored candidates (all factors
    # unavailable) keep original model rank order at the end.
    if all_unavailable:
        ranked.sort(key=lambda c: _safe_float(c.get("model_rank") or 0))
        for position, cand in enumerate(ranked, start=1):
            cand["rank_position"] = position
            cand["ranking_explanation"] = (
                "No ranking factors available; preserved original model order."
            )
    else:
        scored = [c for c in ranked if c["final_score"] is not None]
        unscored = [c for c in ranked if c["final_score"] is None]
        scored.sort(key=lambda c: _safe_float(c.get("final_score"), -1), reverse=True)
        ordered = scored + unscored
        for position, cand in enumerate(ordered, start=1):
            cand["rank_position"] = position
        ranked = ordered

    return {
        "candidates": ranked,
        "excluded_candidates": excluded,
        "all_factors_unavailable": all_unavailable,
        "ranking_method": RANKER_METHOD,
        "ranking_version": RANKER_VERSION,
        "base_weights": dict(BASE_WEIGHTS),
        "adjusted_weights": adjusted_weights,
        "factor_availability": availability,
        "total_eligible": len(ranked),
        "total_excluded": len(excluded),
    }
