# contains the external RDKit that has all chemistry utility functions 
# https://www.rdkit.org/docs/GettingStartedInPython.html

from collections import Counter
from logging import warning

from rdkit import Chem
from rdkit.Chem.MolStandardize import rdMolStandardize

from tools.chemistry.reagent_resolver import build_model_reactants

MAX_ATOMS = 300


def validate_smiles(smiles:str):
    
    result = {
        "is_valid":False,
        "canonical_smiles":None,
        "errors":[],
        "warning":[],
        "mol":None
    }
     
    # Empty Input
    if not smiles.strip():
        result["errors"].append("Empty SMILES string.")
        
    # Syntax Validation
    mol = Chem.MolFromSmiles(smiles)
    
    if mol is None:
        result["errors"].append("Invalid SMILES syntax.")
        return result
    else:
        result["mol"] = mol
        # Canonicalization
        canonical_smiles = Chem.MolToSmiles(mol,True)
        result["canonical_smiles"] = canonical_smiles
    
    # MolStandardize Validation
    validation_messages = rdMolStandardize.ValidateSmiles(smiles)
    if validation_messages:
        for msg in validation_messages:
            if msg.startswith("ERROR"):
                result["errors"].append(msg)
            else:
                result["warning"].append(msg)
        
    
    # Atom Count Check 
    if mol.GetNumAtoms() > MAX_ATOMS:
        result["errors"].append(
            f"Molecule exceeds maximum atom limit of {MAX_ATOMS}"
        )
    
    #  radical species -> freee radical atoms 
    for atom in mol.GetAtoms():
        count =atom.GetNumRadicalElectrons() 
        if count> 0:
            result["errors"].append(f"{count} Radical species found")
            
    # Sanitization Check :This catches many impossible structures.
    try:
        Chem.SanitizeMol(mol)
    except Exception as e:
        result["errors"].append(str(e))
    #  final validation 
    result["is_valid"] = len(result['errors']) == 0  
    
    return result


def _canonical_fragment(smiles: str) -> str | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def _heavy_atom_counts(smiles: str) -> dict[str, int] | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    counts: Counter[str] = Counter()
    for atom in mol.GetAtoms():
        if atom.GetSymbol() == "H":
            continue
        counts[atom.GetSymbol()] += 1
    return dict(counts)


# Maximum number of carbon atoms a mechanism may add to the substrate.
# Oxidation/reduction/elimination preserve the carbon skeleton; substitutions
# may add a small nucleophile (e.g. cyanide); esterification adds an acyl unit.
CARBON_ALLOWANCE = {
    "oxidation": 0,
    "reduction": 0,
    "e1": 0,
    "e2": 0,
    "sn1": 2,
    "sn2": 2,
    "esterification": 4,
}
DEFAULT_CARBON_ALLOWANCE = 2


def _carbon_allowance(mechanism: str | None) -> int:
    if not mechanism:
        return DEFAULT_CARBON_ALLOWANCE
    key = " ".join(str(mechanism).strip().lower().split())
    return CARBON_ALLOWANCE.get(key, DEFAULT_CARBON_ALLOWANCE)


def validate_reaction_product(
    substrate_smiles: str,
    product_smiles: str,
    conditions: dict | None = None,
    mechanism: str | None = None,
    model_reactants: str | None = None,
) -> dict:
    """Check that a predicted product is chemically plausible.

    Guards applied here are deliberately conservative:

    * the product must be a parseable SMILES;
    * the product must differ from every reactant fragment (a model that
      echoes its input has not predicted a reaction);
    * the product cannot add carbon atoms beyond the substrate skeleton plus
      the allowance for the requested mechanism (reagent skeletons such as
      pyridinium in PCC must not inflate the carbon budget);
    * the product cannot contain more non-carbon atoms than the substrate and
      resolvable reagents provide.
    """
    result = {
        "is_valid": False,
        "reasons": [],
        "product_atom_counts": {},
        "input_atom_counts": {},
        "substrate_atom_counts": {},
        "carbon_allowance": None,
        "model_reactants": None,
    }

    product_mol = Chem.MolFromSmiles(product_smiles or "")
    if product_mol is None:
        result["reasons"].append("invalid_product_smiles")
        return result

    product_canonical = Chem.MolToSmiles(product_mol, isomericSmiles=True)

    enriched = model_reactants or build_model_reactants(
        substrate_smiles, conditions
    )
    result["model_reactants"] = enriched

    input_fragments = []
    for fragment in enriched.split("."):
        canonical = _canonical_fragment(fragment)
        if canonical:
            input_fragments.append(canonical)

    if not input_fragments:
        # The validator already approved the substrate; if reagent resolution
        # fails, do not reject the prediction for an infrastructure problem.
        result["is_valid"] = True
        result["reasons"].append("reactants_unparseable")
        return result

    if product_canonical in input_fragments:
        result["reasons"].append(
            f"no_reaction: product matches reactant {product_canonical}"
        )
        return result

    substrate_fragments = [
        canonical
        for canonical in (
            _canonical_fragment(fragment)
            for fragment in (substrate_smiles or "").split(".")
        )
        if canonical
    ] or input_fragments

    product_counts = _heavy_atom_counts(product_canonical) or {}

    substrate_counts: Counter[str] = Counter()
    for fragment in substrate_fragments:
        counts = _heavy_atom_counts(fragment)
        if counts:
            substrate_counts.update(counts)

    input_counts: Counter[str] = Counter()
    for fragment in input_fragments:
        counts = _heavy_atom_counts(fragment)
        if counts:
            input_counts.update(counts)

    result["product_atom_counts"] = product_counts
    result["input_atom_counts"] = dict(input_counts)
    result["substrate_atom_counts"] = dict(substrate_counts)

    allowance = _carbon_allowance(mechanism)
    result["carbon_allowance"] = allowance
    carbon_cap = substrate_counts.get("C", 0) + allowance
    product_carbon = product_counts.get("C", 0)

    if product_carbon > carbon_cap:
        result["reasons"].append(
            "carbon_count_exceeded: "
            f"product={product_carbon} substrate={substrate_counts.get('C', 0)} "
            f"allowance={allowance} mechanism={mechanism or 'unknown'}"
        )
        return result

    exceeded = [
        f"{element} product={count} input={input_counts.get(element, 0)}"
        for element, count in sorted(product_counts.items())
        if element != "C" and count > input_counts.get(element, 0)
    ]

    if exceeded:
        result["reasons"].extend(
            f"atom_count_exceeded: {item}" for item in exceeded
        )
        return result

    result["is_valid"] = True
    return result


    # 7 validation checks 
    
    
    # we can add images of the molecules compound also in later part check rdkit website 
