# ChemStudio Golden Dataset Preparation Report

Prepared: 2026-12-13

## Source

- Golden Dataset: `tests/golden_dataset/reactions.json`
- Source SHA-256 (`reactions.json`): `7bbc3e3e4a573ed77b1d4b6c9dbcf730f0d01647c96266880fa6a2dcdde0f3a3`
- Source PDF: `tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf`
- Source PDF SHA-256: `41d2d36686fc6d6adca31adb32ec93d2dfe5f5b4973f3931a23e8f25126a198e`
- Paper: Insights into targeting SARS-CoV-2: design, synthesis, in silico studies and antiviral evaluation of new dimethylxanthine derivatives (RSC Medicinal Chemistry, 2023); DOI: 10.1039/d3md00056g

## Summary

| Item | Count |
|---|---:|
| Reaction records found | 15 |
| Reaction records exported | 15 |
| Excluded records | 0 |
| Invalid reactant/product SMILES | 0 |
| Records flagged for manual verification (included, not excluded) | 2 |

Output CSV: `tests/model_testing/chemstudio_benchmark/chemstudio_golden_reactions.csv`

## CSV schema

```text
REACTANT,PRODUCT,REAGENT,CATALYST,SOLVENT,reaction_id,reaction_class,source
```

- Schema matches the requested columns: yes.
- `REACTANT` uses the RDKit-canonical reactant SMILES from `canonical_reactant_smiles` (dot-joined for multi-component reactions; 27 components total).
- `PRODUCT` uses `canonical_product_smiles`; `reaction_id`, `reaction_class`, and `source` are copied from `reaction_id`, `reaction_type`, and `source_reference`.
- The stored canonical SMILES are RDKit-canonical forms of the original `reactant_smiles`/`product_smiles`; canonicalizing the originals reproduced the stored canonical values exactly.

## Validation

- RDKit version: `2023.09.5`.
- Reactant SMILES: 27/27 components parsed; 27/27 matched their canonical form. Invalid: 0.
- Product SMILES: 15/15 parsed; 15/15 matched their canonical form. Invalid: 0.
- Product formulas matched the dataset's recorded `product_formula` for 15/15 records.
- Duplicate reaction IDs: 0.
- Duplicate reactant/product pairs: 0.
- Duplicate full CSV rows: 0.
- Reaction IDs preserved in original order: yes.
- `reaction_class`/`source` mismatches: 0.

## Missing optional fields

`REAGENT`, `CATALYST`, and `SOLVENT` are blank for all exported rows. The Golden Dataset stores condition agents by name, not as SMILES; converting those names to structures would add chemical information that is not in the source dataset. The optional SMILES columns are therefore left blank.

| Column | Blank rows | Reason |
|---|---:|---|
| `REAGENT` | 15 | No reagent SMILES in the source dataset |
| `CATALYST` | 15 | No catalyst SMILES in the source dataset |
| `SOLVENT` | 15 | No solvent SMILES in the source dataset |

Existing condition names are listed below for traceability only. They are not SMILES and were not copied into the CSV.

| Reaction | Reagents | Catalysts | Solvents |
|---|---|---|---|
| RXN_001 | K2CO3; KI | KI | DMF |
| RXN_002 | NaH; KI | KI | DMF |
| RXN_003 | Br2; NaOAc | — | HOAc |
| RXN_004 | K2CO3; KI | KI | DMF |
| RXN_005 | NaH; KI | KI | DMF |
| RXN_006 | K2CO3 | — | DMF |
| RXN_007 | K2CO3 | — | DMF |
| RXN_008 | 2-chloroethylamine hydrochloride; K2CO3 | — | DMF |
| RXN_009 | aniline; K2CO3 | — | DMF |
| RXN_010 | K2CO3 | — | DMF |
| RXN_011 | aniline; NaOAc | — | HOAc; DMF |
| RXN_012 | 4-fluoroaniline; NaOAc | — | HOAc; DMF |
| RXN_013 | NaH | — | DMF |
| RXN_014 | — | — | DMF |
| RXN_015 | — | — | DMF |

## Records requiring attention

The following records are included in the CSV, not excluded. The Golden Dataset marks them `requires_manual_verification` because their products are proposed non-isolated intermediates.

| Reaction | Product | Reason |
|---|---|---|
| RXN_013 | `Cn1c(=O)c2c(nc(Br)n2CCC(=O)Nc2ccc(S(N)(=O)=O)cc2)n(C)c1=O` | 17 is drawn in Scheme 3 but is not isolated or characterized. Its SMILES is derived from the Scheme 3 connectivity and is flagged for manual verification. |
| RXN_014 | `Cn1c(=O)c2c(nc3n2CCC(=O)N3c2ccc(S(N)(=O)=O)cc2)n(C)c1=O` | 18 is a proposed, non-isolated keto intermediate. Its SMILES is derived from the Scheme 3 connectivity and the text; it is flagged for manual verification. |

## Exclusions

None. All 15 Golden Dataset reaction records are present in the CSV.

## Scope

This task only prepared and validated the CSV. The original Golden Dataset was not modified. No ReactionT5v2 inference, fine-tuning, API, model, or backend changes were made.
