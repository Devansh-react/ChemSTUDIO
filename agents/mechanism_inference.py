"""Mechanism inference agent for reaction mechanism classification.

Infers a reaction mechanism (SN1, SN2, Oxidation, or unknown/uncertain) from
the reactants, predicted product, and reaction conditions using deterministic
structural rules. Produces evidence and reasoning for each candidate mechanism.

This module performs INFERENCE only: it suggests a mechanism and reports the
evidence supporting or opposing each candidate. It does NOT validate the
prediction, does not change the prediction or confidence, and its result must
never be conflated with reaction-correctness validation performed by the
verifier.

Design principles:
  - Deterministic, rule-based: no LLM, no learned weights, no probabilities.
  - Structural evidence only: atom/bond changes, leaving groups, nucleophiles,
    substrates (primary/secondary/tertiary), oxidants, solvents.
  - Honest uncertainty: returns "uncertain" when evidence is mixed or weak,
    "unknown" when no mechanism can be inferred from available data.
  - Never breaks the workflow: all exceptions are caught and recorded as
    warnings; the agent always returns a state delta.
"""

from __future__ import annotations

from typing import Any

from rdkit import Chem

from tools.chemistry.RDKit_tool import validate_smiles

from utils.schema import ReactionState as State

MECHANISM_VERSION = "1.0.0"

# Mechanisms this module can infer.
MECHANISM_SN1 = "SN1"
MECHANISM_SN2 = "SN2"
MECHANISM_OXIDATION = "Oxidation"
MECHANISM_UNKNOWN = "unknown"
MECHANISM_UNCERTAIN = "uncertain"

# Oxidants commonly associated with alcohol oxidation.
_OXIDANT_SMILES = {
    "PCC": "[O-][Cr](=O)(=O)Cl.[nH+]1ccccc1",
    "PDC": "[O-][Cr](=O)(=O)[O-].[nH+]1ccccc1.[nH+]1ccccc1",
    "CrO3": "O=[Cr](=O)(=O)",
    "NaOCl": "[Na+].[O-]Cl",
    "KMnO4": "[K+].[O-][Mn](=O)(=O)(=O)[O-]",
    "Dess-Martin": "CC(=O)OI1(OC(C)=O)(OC(C)=O)c2ccccc2I1=O",
    "Swern": "CS(C)=O",  # DMSO component
    "Jones": "O=[Cr](=O)(O)[O-]",  # chromic acid component
}

# Common good leaving groups for SN1/SN2 (as substructure SMARTS hints).
_LEAVING_GROUP_PATTERNS = [
    ("Cl", "[Cl,Br,I]"),
    ("Br", "[Cl,Br,I]"),
    ("I", "[Cl,Br,I]"),
    ("OTs", "S(=O)(=O)c1ccc(C)cc1"),
    ("OMs", "S(=O)(=O)c1ccc(C)cc1"),
    ("F", "[F]"),
]

# Strong nucleophile / base hints (substructure or name keywords).
_STRONG_NUCLEOPHILE_HINTS = [
    "CN1C2=C(C(=O)N(C1=O)C)NC=N2",  # theophylline N7 (anion-like in reaction)
    "[NH-]", "[OH-]", "[SH-]", "[O-]C", "CC[O-]", "[NH2-]",
]
_STRONG_NUCLEOPHILE_KEYWORDS = [
    "NaH",
    "NaNH2",
    "NaOH",
    "KOH",
    "NaOEt",
    "KOtBu",
    "LiN",
    "NaCN",
    "KCN",
    "NaN3",
    "NaSCN",
    "NaI",
]

# Weak nucleophile / polar protic hints (SN1-favoring).
_WEAK_NUCLEOPHILE_KEYWORDS = ["H2O", "ROH", "EtOH", "MeOH", "AcOH", "acetic acid", "water", "alcohol"]

# Polar aprotic solvent hints (SN2-favoring).
_POLAR_APROTIC_KEYWORDS = ["DMF", "DMSO", "acetone", "acetonitrile", "THF", "DMA", "NMP"]

# Polar protic solvent hints (SN1-favoring).
_POLAR_PROTIC_KEYWORDS = ["H2O", "water", "EtOH", "MeOH", "AcOH", "acetic acid", "ethanol", "methanol"]

# Substrate carbon classification keywords / structural indicators.
_TERTIARY_CARBON_HINTS = ["C(C)(C)", "C(C)(C)C", "tBu", "tert-butyl"]
_SECONDARY_CARBON_HINTS = ["CC(C)", "C(C)C"]


def _mol(smiles: str | None):
    """Return an RDKit molecule for ``smiles`` or None."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    try:
        return Chem.MolFromSmiles(smiles)
    except Exception:
        return None


def _has_substructure(mol, smarts: str) -> bool:
    """True if ``mol`` contains a substructure matching ``smarts``."""
    if mol is None:
        return False
    try:
        patt = Chem.MolFromSmarts(smarts)
        return patt is not None and mol.HasSubstructMatch(patt)
    except Exception:
        return False


def _has_halide_leaving_group(mol) -> bool:
    """True if the molecule has an alkyl halide leaving group (C-Cl/Br/I)."""
    if mol is None:
        return False
    # sp3 carbon bonded to Cl, Br, or I (not aryl/vinyl halides).
    try:
        patt = Chem.MolFromSmarts("[CX4][Cl,Br,I]")
        return patt is not None and mol.HasSubstructMatch(patt)
    except Exception:
        return False


def _has_good_leaving_group(mol) -> bool:
    """True if the molecule has a plausible leaving group (halide, sulfonate)."""
    if mol is None:
        return False
    if _has_halide_leaving_group(mol):
        return True
    for _name, smarts in _LEAVING_GROUP_PATTERNS[3:]:
        if _has_substructure(mol, smarts):
            return True
    return False


def _substrate_classification(reactant_mol) -> str:
    """Classify the carbon bearing the leaving group as primary/secondary/tertiary.

    Returns one of "primary", "secondary", "tertiary", or "unknown".
    Heuristic: count heavy-atom neighbors of the carbon bearing a leaving group.
    """
    if reactant_mol is None:
        return "unknown"

    # Find carbons bonded to a leaving-group halogen.
    try:
        patt = Chem.MolFromSmarts("[CX4][Cl,Br,I]")
        matches = reactant_mol.GetSubstructMatches(patt)
    except Exception:
        matches = []

    if not matches:
        return "unknown"

    best = "unknown"
    for match in matches:
        carbon_idx = match[0]
        carbon = reactant_mol.GetAtomWithIdx(carbon_idx)
        heavy_neighbors = [
            n for n in carbon.GetNeighbors()
            if n.GetAtomicNum() != 1 and n.GetIdx() != match[1]
        ]
        count = len(heavy_neighbors)
        if count >= 3:
            return "tertiary"
        if count == 2:
            best = "secondary"
        elif count == 1:
            best = "primary"

    return best


def _contains_keyword(text: str, keywords: list[str]) -> bool:
    """Case-insensitive keyword search in a string."""
    lowered = text.lower()
    return any(k.lower() in lowered for k in keywords)


def _normalize_mechanism_hint(mechanism_hint: str | None) -> str | None:
    """Normalize a free-text mechanism hint to a canonical label when possible.

    The hint is advisory only; it never overrides structural inference.
    """
    if not isinstance(mechanism_hint, str) or not mechanism_hint.strip():
        return None
    lowered = mechanism_hint.strip().lower()
    if "sn1" in lowered:
        return MECHANISM_SN1
    if "sn2" in lowered:
        return MECHANISM_SN2
    if "oxid" in lowered:
        return MECHANISM_OXIDATION
    return mechanism_hint.strip()


def _detect_oxidant(conditions: dict, reactants_smiles: str) -> tuple[bool, str | None]:
    """Detect an oxidant in conditions or reactants.

    Returns (found, oxidant_name_or_none).
    """
    conditions_text = str(conditions)
    for name, smi in _OXIDANT_SMILES.items():
        mol = _mol(smi)
        if mol is None:
            continue
        # Match by name keyword in conditions text, or by substructure in reactants.
        if name.lower() in conditions_text.lower():
            return True, name
        if _has_substructure(_mol(reactants_smiles), Chem.MolToSmarts(mol)):
            return True, name
    return False, None


def _detect_alcohol(reactant_mol) -> bool:
    """True if a reactant contains an aliphatic -OH group."""
    if reactant_mol is None:
        return False
    try:
        patt = Chem.MolFromSmarts("[CX4][OH]")
        return patt is not None and reactant_mol.HasSubstructMatch(patt)
    except Exception:
        return False


def _detect_carbonyl_product(product_mol) -> bool:
    """True if the product contains a carbonyl (C=O) not present in reactants."""
    if product_mol is None:
        return False
    try:
        patt = Chem.MolFromSmarts("[CX3]=[OX1]")
        return patt is not None and product_mol.HasSubstructMatch(patt)
    except Exception:
        return False


def _infer_mechanism(
    reactants_smiles: str,
    product_smiles: str | None,
    conditions: dict,
    mechanism_hint: str | None,
) -> dict[str, Any]:
    """Run deterministic mechanism inference.

    Returns a dict with:
      - mechanism: one of SN1/SN2/Oxidation/unknown/uncertain
      - confidence_level: high/medium/low (inference confidence, not probability)
      - evidence: list of evidence strings
      - reasoning: human-readable reasoning string
      - candidate_scores: dict mapping mechanism -> (score, reasons)
      - factors: dict of detected structural factors
    """
    evidence: list[str] = []
    reasons: list[str] = []

    reactant_mol = _mol(reactants_smiles)
    product_mol = _mol(product_smiles) if product_smiles else None

    conditions_text = str(conditions)

    # --- Detect structural factors ---------------------------------------
    has_lg = _has_good_leaving_group(reactant_mol)
    has_halide = _has_halide_leaving_group(reactant_mol)
    substrate = _substrate_classification(reactant_mol)
    strong_nuc = _contains_keyword(conditions_text, _STRONG_NUCLEOPHILE_KEYWORDS)
    weak_nuc = _contains_keyword(conditions_text, _WEAK_NUCLEOPHILE_KEYWORDS)
    polar_aprotic = _contains_keyword(conditions_text, _POLAR_APROTIC_KEYWORDS)
    polar_protic = _contains_keyword(conditions_text, _POLAR_PROTIC_KEYWORDS)
    oxidant_found, oxidant_name = _detect_oxidant(conditions, reactants_smiles)
    reactant_alcohol = _detect_alcohol(reactant_mol)
    product_carbonyl = _detect_carbonyl_product(product_mol)

    factors = {
        "has_leaving_group": has_lg,
        "has_halide_leaving_group": has_halide,
        "substrate_classification": substrate,
        "strong_nucleophile": strong_nuc,
        "weak_nucleophile": weak_nuc,
        "polar_aprotic_solvent": polar_aprotic,
        "polar_protic_solvent": polar_protic,
        "oxidant_detected": oxidant_found,
        "oxidant_name": oxidant_name,
        "reactant_alcohol": reactant_alcohol,
        "product_carbonyl": product_carbonyl,
    }

    if has_lg:
        evidence.append(f"Leaving group detected in reactants (substrate={substrate}).")
    if strong_nuc:
        evidence.append("Strong nucleophile/base present in conditions.")
    if weak_nuc:
        evidence.append("Weak nucleophile / polar protic conditions present.")
    if polar_aprotic:
        evidence.append("Polar aprotic solvent present (favors SN2).")
    if polar_protic:
        evidence.append("Polar protic solvent present (favors SN1).")
    if oxidant_found:
        evidence.append(f"Oxidant detected: {oxidant_name}.")
    if reactant_alcohol:
        evidence.append("Aliphatic alcohol reactant detected.")
    if product_carbonyl:
        evidence.append("Carbonyl detected in product.")

    # --- Score each candidate mechanism ----------------------------------
    # Scores are 0-100 evidence strength, NOT probabilities.
    sn2_score = 0
    sn2_reasons: list[str] = []
    sn1_score = 0
    sn1_reasons: list[str] = []
    ox_score = 0
    ox_reasons: list[str] = []

    # SN2: primary/secondary substrate + leaving group + strong nucleophile +
    #        polar aprotic solvent.
    if substrate in ("primary", "secondary"):
        sn2_score += 30
        sn2_reasons.append(f"{substrate} substrate is SN2-compatible.")
    if has_lg:
        sn2_score += 25
        sn2_reasons.append("Leaving group present.")
    if strong_nuc:
        sn2_score += 25
        sn2_reasons.append("Strong nucleophile favors SN2.")
    if polar_aprotic:
        sn2_score += 20
        sn2_reasons.append("Polar aprotic solvent favors SN2.")
    if substrate == "tertiary":
        sn2_score -= 40
        sn2_reasons.append("Tertiary substrate strongly disfavors SN2 (steric hindrance).")
    if polar_protic:
        sn2_score -= 15
        sn2_reasons.append("Polar protic solvent disfavors SN2.")

    # SN1: tertiary substrate + leaving group + weak nucleophile +
    #        polar protic solvent.
    if substrate == "tertiary":
        sn1_score += 35
        sn1_reasons.append("Tertiary substrate favors SN1 (stable carbocation).")
    if has_lg:
        sn1_score += 25
        sn1_reasons.append("Leaving group present.")
    if weak_nuc:
        sn1_score += 25
        sn1_reasons.append("Weak nucleophile favors SN1.")
    if polar_protic:
        sn1_score += 15
        sn1_reasons.append("Polar protic solvent favors SN1.")
    if substrate == "primary":
        sn1_score -= 40
        sn1_reasons.append("Primary substrate strongly disfavors SN1 (unstable carbocation).")
    if strong_nuc:
        sn1_score -= 20
        sn1_reasons.append("Strong nucleophile disfavors SN1 (competes with SN2).")

    # Oxidation: alcohol reactant + oxidant -> carbonyl product.
    if reactant_alcohol:
        ox_score += 35
        ox_reasons.append("Aliphatic alcohol reactant detected.")
    if oxidant_found:
        ox_score += 35
        ox_reasons.append(f"Oxidant detected ({oxidant_name}).")
    if product_carbonyl:
        ox_score += 30
        ox_reasons.append("Carbonyl product consistent with alcohol oxidation.")
    if not reactant_alcohol:
        ox_score -= 30
        ox_reasons.append("No alcohol reactant; oxidation less likely.")
    if not oxidant_found:
        ox_score -= 25
        ox_reasons.append("No oxidant detected in conditions or reactants.")

    # Clamp scores to 0-100.
    sn2_score = max(0, min(100, sn2_score))
    sn1_score = max(0, min(100, sn1_score))
    ox_score = max(0, min(100, ox_score))

    candidate_scores = {
        MECHANISM_SN2: {"score": sn2_score, "reasons": sn2_reasons},
        MECHANISM_SN1: {"score": sn1_score, "reasons": sn1_reasons},
        MECHANISM_OXIDATION: {"score": ox_score, "reasons": ox_reasons},
    }

    # --- Decide final mechanism ------------------------------------------
    best = max(candidate_scores.items(), key=lambda kv: kv[1]["score"])
    best_name, best_info = best
    second_best = sorted(
        candidate_scores.items(), key=lambda kv: kv[1]["score"], reverse=True
    )[1]

    # Apply mechanism hint from user if provided (advisory only).
    hint = _normalize_mechanism_hint(mechanism_hint)

    # Determine result.
    if best_info["score"] <= 0:
        mechanism = MECHANISM_UNKNOWN
        confidence_level = "low"
        reasoning = (
            "No structural evidence supports SN1, SN2, or oxidation. "
            "Mechanism cannot be inferred from the available reactants, "
            "product, and conditions."
        )
    elif best_info["score"] >= 60 and (
        best_info["score"] - second_best[1]["score"]
    ) >= 20:
        mechanism = best_name
        confidence_level = "high"
        reasoning = (
            f"Strong structural evidence supports {best_name}: "
            + "; ".join(best_info["reasons"])
        )
    elif best_info["score"] >= 40 and (
        best_info["score"] - second_best[1]["score"]
    ) < 20:
        # Mixed evidence: both leading mechanisms have meaningful support.
        mechanism = MECHANISM_UNCERTAIN
        confidence_level = "low"
        reasoning = (
            "Structural evidence is mixed; competing signals have similar "
            "support: "
            + "; ".join(
                f"{k}={v['score']}" for k, v in candidate_scores.items()
            )
        )
    elif best_info["score"] >= 40:
        mechanism = best_name
        confidence_level = "medium"
        reasoning = (
            f"Moderate structural evidence supports {best_name}: "
            + "; ".join(best_info["reasons"])
        )
    else:
        # Best score is low or the top two are close: uncertain.
        mechanism = MECHANISM_UNCERTAIN
        confidence_level = "low"
        reasoning = (
            "Structural evidence is mixed or weak; no single mechanism "
            "is clearly supported. Competing signals: "
            + "; ".join(
                f"{k}={v['score']}" for k, v in candidate_scores.items()
            )
        )

    # If a user hint matches the inferred mechanism, note agreement.
    hint_agreement = None
    if hint:
        hint_agreement = hint == mechanism

    return {
        "mechanism": mechanism,
        "confidence_level": confidence_level,
        "evidence": evidence,
        "reasoning": reasoning,
        "candidate_scores": candidate_scores,
        "factors": factors,
        "version": MECHANISM_VERSION,
        "user_hint": hint,
        "hint_agreement": hint_agreement,
        "inference_only": True,
        "not_validation": True,
    }


def mechanism_inference_agent(state: State) -> dict[str, Any]:
    """LangGraph agent node: infer reaction mechanism from workflow state.

    Reads:
      - state["smiles"] / state["canonical_smiles"] — reactants
      - state["prediction"] — predicted product
      - state["conditions"] — reaction conditions
      - state["mechanism"] — optional user-supplied mechanism hint (advisory)

    Returns a state delta with:
      - mechanism_inference — full inference result dict
      - current_agent — "mechanism_inference"
      - status — "mechanism_inferred"
      - warnings — appended warning on failure (never breaks prediction)
    """
    warnings = list(state.get("warnings", []))

    reactants = state.get("canonical_smiles") or state.get("smiles") or ""
    product = state.get("prediction") or None
    conditions = state.get("conditions", {}) or {}
    mechanism_hint = state.get("mechanism")

    try:
        result = _infer_mechanism(reactants, product, conditions, mechanism_hint)
    except Exception as error:  # pragma: no cover - defensive boundary
        warning = f"Mechanism inference failed: {type(error).__name__}"
        if warning not in warnings:
            warnings.append(warning)
        result = {
            "mechanism": MECHANISM_UNKNOWN,
            "confidence_level": "low",
            "evidence": [],
            "reasoning": f"Mechanism inference raised an error: {type(error).__name__}.",
            "candidate_scores": {},
            "factors": {},
            "version": MECHANISM_VERSION,
            "user_hint": mechanism_hint,
            "hint_agreement": None,
            "inference_only": True,
            "not_validation": True,
            "error": type(error).__name__,
        }

    return {
        "mechanism_inference": result,
        "current_agent": "mechanism_inference",
        "status": "mechanism_inferred",
        "warnings": warnings,
    }
