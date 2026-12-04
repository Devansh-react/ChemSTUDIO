"""Resolve reagent/solvent names to SMILES for model input enrichment.

The deployed reaction model expects a dot-separated reactant SMILES string
(its training format is ``<mechanism>: <reactants>``). Reaction conditions
such as the oxidant are therefore folded into the reactants string, because
the remote endpoint only accepts ``reactants`` and ``mechanism``.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any, Iterable, Optional
from urllib.parse import quote

import requests
from rdkit import Chem, rdBase


# Common reagents, catalysts and condition agents. Values are canonical SMILES
# sourced from PubChem. Keys are normalised to lower-case words.
REAGENT_SMILES: dict[str, str] = {
    # Chromium oxidants
    "pcc": "[O-][Cr](=O)(=O)Cl.[nH+]1ccccc1",
    "pyridinium chlorochromate": "[O-][Cr](=O)(=O)Cl.[nH+]1ccccc1",
    "pdc": "C1=CC=NC=C1.C1=CC=NC=C1.O[Cr](=O)(=O)O[Cr](=O)(=O)O",
    "pyridinium dichromate": "C1=CC=NC=C1.C1=CC=NC=C1.O[Cr](=O)(=O)O[Cr](=O)(=O)O",
    "cro3": "O=[Cr](=O)=O",
    "chromium trioxide": "O=[Cr](=O)=O",
    "jones reagent": "O=[Cr](=O)=O.OS(=O)(=O)O",
    # Hydride reductants
    "nabh4": "[BH4-].[Na+]",
    "sodium borohydride": "[BH4-].[Na+]",
    "lialh4": "[Li+].[AlH4-]",
    "lithium aluminium hydride": "[Li+].[AlH4-]",
    "lithium aluminum hydride": "[Li+].[AlH4-]",
    "dibal-h": "CC(C)C[AlH2]",
    "dibal": "CC(C)C[AlH2]",
    # Permanganate / periodate / peroxide
    "kmno4": "[O-][Mn](=O)(=O)=O.[K+]",
    "potassium permanganate": "[O-][Mn](=O)(=O)=O.[K+]",
    "naio4": "[O-]I(=O)(=O)=O.[Na+]",
    "sodium periodate": "[O-]I(=O)(=O)=O.[Na+]",
    "h2o2": "OO",
    "hydrogen peroxide": "OO",
    "mcpha": "C1=CC(=CC(=C1)Cl)C(=O)OO",
    "mcpba": "C1=CC(=CC(=C1)Cl)C(=O)OO",
    "m-chloroperbenzoic acid": "C1=CC(=CC(=C1)Cl)C(=O)OO",
    "oso4": "O=[Os](=O)(=O)=O",
    "osmium tetroxide": "O=[Os](=O)(=O)=O",
    # Bases / acids
    "naoh": "[OH-].[Na+]",
    "sodium hydroxide": "[OH-].[Na+]",
    "koh": "[OH-].[K+]",
    "potassium hydroxide": "[OH-].[K+]",
    "naome": "C[O-].[Na+]",
    "sodium methoxide": "C[O-].[Na+]",
    "naoet": "CC[O-].[Na+]",
    "sodium ethoxide": "CC[O-].[Na+]",
    "t-buok": "CC(C)(C)[O-].[K+]",
    "potassium tert-butoxide": "CC(C)(C)[O-].[K+]",
    "lda": "[Li+].CC(C)[N-]C(C)C",
    "lithium diisopropylamide": "[Li+].CC(C)[N-]C(C)C",
    "n-buli": "[Li].CCC[CH2]",
    "n-butyllithium": "[Li].CCC[CH2]",
    "h2so4": "OS(=O)(=O)O",
    "sulfuric acid": "OS(=O)(=O)O",
    "hcl": "Cl",
    "hydrochloric acid": "Cl",
    "hno3": "O[N+](=O)[O-]",
    "nitric acid": "O[N+](=O)[O-]",
    "acoh": "CC(=O)O",
    "acetic acid": "CC(=O)O",
    "tfa": "OC(=O)C(F)(F)F",
    "trifluoroacetic acid": "OC(=O)C(F)(F)F",
    # Nucleophiles / salts
    "nacn": "[C-]#N.[Na+]",
    "sodium cyanide": "[C-]#N.[Na+]",
    "nan3": "[N-]=[N+]=[N-].[Na+]",
    "sodium azide": "[N-]=[N+]=[N-].[Na+]",
    "nabh3cn": "[BH3-]C#N.[Na+]",
    "sodium cyanoborohydride": "[BH3-]C#N.[Na+]",
    "nah": "[H-].[Na+]",
    "sodium hydride": "[H-].[Na+]",
    "nh3": "N",
    "ammonia": "N",
    # Amines / ligands
    "pyridine": "C1=CC=NC=C1",
    "et3n": "CCN(CC)CC",
    "triethylamine": "CCN(CC)CC",
    "dipea": "CC(C)N(C(C)C)C(C)C",
    "dmap": "CN(C)C1=CC=NC=C1",
    "pph3": "C1=CC=C(C=C1)P(C1=CC=CC=C1)C1=CC=CC=C1",
    "triphenylphosphine": "C1=CC=C(C=C1)P(C1=CC=CC=C1)C1=CC=CC=C1",
    # Coupling / activating agents
    "dcc": "C1CCC(CC1)N=C=NCC1CCCCC1",
    "edc": "CCN=C=NCCCN(C)C",
    "hatu": "CN(C)C(=[N+](C)C)ON1C(=O)N2N=CN=C2C1=O",
    "socl2": "O=S(Cl)Cl",
    "thionyl chloride": "O=S(Cl)Cl",
    "pocl3": "O=P(Cl)(Cl)Cl",
    "phosphorus oxychloride": "O=P(Cl)(Cl)Cl",
    "pbr3": "BrP(Br)Br",
    "phosphorus tribromide": "BrP(Br)Br",
    # Halogenating agents
    "nbs": "O=C1CCC(=O)N1Br",
    "ncs": "O=C1CCC(=O)N1Cl",
    "br2": "BrBr",
    "bromine": "BrBr",
    "cl2": "ClCl",
    "chlorine": "ClCl",
    "i2": "II",
    "iodine": "II",
    # Metals / catalysts
    "pd/c": "[Pd]",
    "palladium on carbon": "[Pd]",
    "pd(oac)2": "CC(=O)O[Pd]OC(C)=O",
    "pd(pph3)4": "C1=CC=C(C=C1)P(C1=CC=CC=C1)C1=CC=CC=C1.C1=CC=C(C=C1)P(C1=CC=CC=C1)C1=CC=CC=C1.C1=CC=C(C=C1)P(C1=CC=CC=C1)C1=CC=CC=C1.C1=CC=C(C=C1)P(C1=CC=CC=C1)C1=CC=CC=C1.[Pd]",
    "cui": "[Cu+].[I-]",
    "copper(i) iodide": "[Cu+].[I-]",
    "zn": "[Zn]",
    "zinc": "[Zn]",
    "fe": "[Fe]",
    "iron": "[Fe]",
    "sncl2": "Cl[Sn]Cl",
    "tin(ii) chloride": "Cl[Sn]Cl",
    "ticl4": "Cl[Ti](Cl)(Cl)Cl",
    "alcl3": "Cl[Al](Cl)Cl",
    "bf3": "FB(F)F",
    "bf3.oet2": "FB(F)F.CCOCC",
    # Simple gases / solvents that can participate
    "h2": "[H][H]",
    "hydrogen": "[H][H]",
    "o2": "O=O",
    "oxygen": "O=O",
    "dcm": "C(Cl)Cl",
    "dichloromethane": "C(Cl)Cl",
    "methylene chloride": "C(Cl)Cl",
    "dmf": "CN(C)C=O",
    "n,n-dimethylformamide": "CN(C)C=O",
    "thf": "C1CCOC1",
    "tetrahydrofuran": "C1CCOC1",
    "dmso": "CS(=O)C",
    "dimethyl sulfoxide": "CS(=O)C",
    "mecn": "CC#N",
    "acetonitrile": "CC#N",
    "toluene": "CC1=CC=CC=C1",
    "et2o": "CCOCC",
    "diethyl ether": "CCOCC",
    "etoac": "CCOC(C)=O",
    "ethyl acetate": "CCOC(C)=O",
    "etoh": "CCO",
    "ethanol": "CCO",
    "meoh": "CO",
    "methanol": "CO",
    "h2o": "O",
    "water": "O",
}

_REAGENT_FIELDS = (
    "reagent",
    "reagents",
    "catalyst",
    "oxidant",
    "oxidizing_agent",
    "reducing_agent",
    "base",
    "acid",
    "additive",
)

_CACHE: dict[str, Optional[str]] = {}
_CACHE_LOCK = threading.Lock()


def _canonicalize(smiles: str) -> Optional[str]:
    if not smiles or not isinstance(smiles, str):
        return None
    # Names such as "NaCN" are not SMILES; keep RDKit's parse errors out of
    # the API logs while still allowing genuine SMILES to pass through.
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(smiles.strip())
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def _normalize(name: Any) -> str:
    text = re.sub(r"\s+", " ", str(name).strip().strip(". ")).lower()
    return text


def _looks_like_smiles(value: str) -> bool:
    return _canonicalize(value) is not None


def _iter_condition_values(value: Any) -> Iterable[str]:
    if value is None:
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_condition_values(item)
        return
    text = str(value).strip()
    if not text:
        return
    # A complete SMILES string may contain charges such as ``[Na+]``; never
    # split those on ``+``. If the whole value parses, treat it as one entry.
    if _looks_like_smiles(text):
        yield text
        return
    for part in re.split(r"[,;]|\band\b", text, flags=re.IGNORECASE):
        part = part.strip()
        if part:
            yield part


def _pubchem_lookup(name: str) -> Optional[str]:
    if os.getenv("REAGENT_RESOLVER_PUBCHEM", "1") == "0":
        return None
    url = (
        "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/"
        f"{quote(name)}/property/CanonicalSMILES/JSON"
    )
    try:
        response = requests.get(url, timeout=4)
        response.raise_for_status()
        payload = response.json()
        props = payload["PropertyTable"]["Properties"][0]
        smiles = (
            props.get("CanonicalSMILES")
            or props.get("ConnectivitySMILES")
            or props.get("SMILES")
        )
        return _canonicalize(smiles) if smiles else None
    except Exception:
        return None


def resolve_reagent_smiles(value: Any) -> Optional[str]:
    """Return a canonical SMILES for a reagent name or SMILES, else ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    # Abbreviations such as PCC, NBS and NCS are themselves parseable SMILES
    # (C-C-P, N-B-S, N-C-S), so known names must win over SMILES detection.
    key = _normalize(text)
    if key in REAGENT_SMILES:
        return _canonicalize(REAGENT_SMILES[key])

    direct = _canonicalize(text)
    if direct:
        return direct

    with _CACHE_LOCK:
        if key in _CACHE:
            return _CACHE[key]

    resolved = _pubchem_lookup(text)
    with _CACHE_LOCK:
        _CACHE[key] = resolved
    return resolved


def collect_reagent_smiles(conditions: dict[str, Any] | None) -> list[str]:
    """Resolve all reagent-like condition fields into unique SMILES."""
    if not conditions:
        return []

    resolved: list[str] = []
    seen: set[str] = set()
    for field in _REAGENT_FIELDS:
        for value in _iter_condition_values(conditions.get(field)):
            smiles = resolve_reagent_smiles(value)
            if smiles and smiles not in seen:
                seen.add(smiles)
                resolved.append(smiles)
    return resolved


def build_model_reactants(
    substrate_smiles: str | None,
    conditions: dict[str, Any] | None = None,
) -> str:
    """Fold resolvable reagents into the dot-separated model reactants."""
    base = (substrate_smiles or "").strip()
    fragments = [fragment for fragment in base.split(".") if fragment]
    seen = {canonical for canonical in (_canonicalize(f) for f in fragments) if canonical}

    for smiles in collect_reagent_smiles(conditions):
        if smiles not in seen:
            fragments.append(smiles)
            seen.add(smiles)

    return ".".join(fragments)
