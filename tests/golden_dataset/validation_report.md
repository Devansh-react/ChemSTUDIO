# Golden Dataset Validation Report

Validation date: 2026-12-11

Toolkit: RDKit **2023.09.5** (`rdkit.__version__` in `metadata.json`).

Dataset files:

- `tests/golden_dataset/metadata.json`
- `tests/golden_dataset/reactions.json`
- `tests/golden_dataset/retrieval_qa.json`
- `tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf`

## 1. Validation rules

1. Every reactant and product SMILES must parse with
   `rdkit.Chem.MolFromSmiles` and survive sanitization.
2. The stored canonical SMILES must equal `Chem.MolToSmiles(mol)`.
3. Product molecular formula and molecular weight must equal the values
   calculated by RDKit.
4. If the paper reports an elemental formula, the RDKit formula must match it.
5. A structure that cannot be recovered confidently from the paper is marked
   `requires_manual_verification`; it is never promoted to "validated".
6. Every QA source passage must occur on its stated PDF page.
7. The source PDF hash and page count must match `metadata.json`.

## 2. Automated result

Command:

```text
python -m pytest tests/test_golden_pdf_e2e.py -q -k dataset_is_source_grounded
```

Result:

```text
1 passed, 7 deselected, 1 warning in 3.39s
```

The automated test validates:

- SHA-256 of the preserved PDF;
- 22 pages and 6,513,066 bytes;
- 15 unique reaction IDs and 30 unique question IDs;
- 26 unique canonical structures across all reactants and products;
- all SMILES parse and canonicalize;
- all 10 paper-reported product formulas match RDKit;
- exactly RXN_013 and RXN_014 are flagged for manual verification;
- all 30 QA passages are present on their stated PDF pages.

## 3. Product formula and molecular-weight validation

| Reaction | Product formula | RDKit MW | Paper formula | Match | Status |
|---|---|---|---|---|---|
| RXN_001 | C16H17N5O3 | 327.34 | C16H17N5O3 | yes | validated |
| RXN_002 | C20H20N8O5S | 484.50 | C20H20N8O5S | yes | validated |
| RXN_003 | C7H7BrN4O2 | 259.06 | not reported | n/a | validated |
| RXN_004 | C19H18N8O5S | 470.47 | C19H18N8O5S | yes | validated |
| RXN_005 | C20H20N8O5S | 484.50 | C20H20N8O5S | yes | validated |
| RXN_006 | C15H14BrN5O3 | 392.21 | not reported | n/a | validated |
| RXN_007 | C15H13BrFN5O3 | 410.20 | not reported | n/a | validated |
| RXN_008 | C17H19ClN6O3 | 390.83 | C17H19ClN6O3 | yes | validated |
| RXN_009 | C21H19FN6O3 | 422.42 | C21H19FN6O3 | yes | validated |
| RXN_010 | C16H16BrN5O3 | 406.24 | C16H16BrN5O3 | yes | validated |
| RXN_011 | C22H22N6O3 | 418.46 | C22H22N6O3 | yes | validated |
| RXN_012 | C22H21FN6O3 | 436.45 | C22H21FN6O3 | yes | validated |
| RXN_013 | C16H17BrN6O5S | 485.32 | not reported | n/a | **manual verification** |
| RXN_014 | C16H16N6O5S | 404.41 | not reported | n/a | **manual verification** |
| RXN_015 | C16H16N6O5S | 404.41 | C16H16N6O5S | yes | validated |

Paper-reported formula agreement: **10/10**.

## 4. Structural evidence used

The following independent evidence was used when available:

- **Compound 3**: paper formula C16H17N5O3; 1H NMR shows two CH2 groups at
  3.91 and 4.29 ppm and one purine H at 7.86 ppm, consistent with N7
  alkylation.
- **Compound 5**: paper formula C20H20N8O5S; NMR shows the propanamide CH2
  pattern and the sulfonamide NH signals.
- **Compounds 9a and 9b**: theobromine N1-alkylated cores, consistent with the
  reported purine H and CH2 signals; formulas C19H18N8O5S and C20H20N8O5S.
- **Compounds 12a and 12b**: C8 amino substitution products; formulas
  C17H19ClN6O3 and C21H19FN6O3.
- **Compounds 14, 15a and 15b**: N7-alkylated 8-bromo/8-arylamino theophyllines;
  formulas C16H16BrN5O3, C22H22N6O3 and C22H21FN6O3.
- **Compound 16**: 3-chloro-N-(4-sulfamoylphenyl)propanamide, C9H11ClN2O3S.
- **Compound 19**: the isolated enol. The 1H NMR reports CH2 at 4.71 ppm, an
  ethylenic H at 8.06 ppm and OH at 10.61 ppm; the 13C NMR reports the
  ethylenic C–OH at 166.8 ppm. The enol SMILES reproduces formula
  C16H16N6O5S and MW 404.40.

## 5. Flagged structures

### RXN_013 — compound 17

- Drawn in Scheme 3 as the N7-alkylated product of 6 with 16.
- The paper states it is not isolated; it cyclizes in situ.
- Its SMILES is derived from the Scheme 3 connectivity.
- Status: `requires_manual_verification`.

### RXN_014 — compound 18

- Proposed keto intermediate formed by intramolecular aromatic nucleophilic
  substitution of the C-8 bromide.
- Not isolated or characterized.
- Its SMILES is derived from the mechanism text and Scheme 3.
- Status: `requires_manual_verification`.

No other structure depends on an unverified intermediate.

## 6. QA source-grounding validation

All 30 questions passed:

- 30/30 source passages found on the stated PDF page;
- 30/30 expected answers and keyword lists are non-empty;
- difficulty distribution: 7 easy, 16 medium, 7 hard;
- pages covered: 1, 2, 4, 5, 6, 7, 11, 12, 14, 15, 16, 17.

The QA set deliberately includes numerical questions (IC50, selectivity index,
docking scores, MM-PBSA, RMSD/RMSF) and procedural questions (reagents,
solvents, temperature, time, yield) so retrieval quality is measured on both
narrative and table-like content.

## 7. Known limitations

1. The paper has no machine-readable reaction SMILES or structured tables. All
   structures were transcribed from rendered schemes/names.
2. Compounds 17 and 18 are non-isolated intermediates and remain flagged.
3. Compound 6 and compounds 11a/11b are prepared according to cited refs. 54
   and 53; the paper does not reproduce those procedures.
4. Scheme 2 and the Experimental section disagree on the base for 9a. Both
   statements are preserved; the dataset does not claim one is correct.
5. The retrieval QA labels are exact source passages, not independently written
   paraphrase judgements. They measure whether the ingested paper is retrievable
   at the correct page/chunk, not whether a generative model writes a good answer.
6. No prediction quality claim is made when the remote reaction model is
   unavailable. The E2E test asserts the API's honest-failure contract instead.

## 8. Verdict

- Dataset integrity: **pass**
- SMILES validity: **pass**
- Canonicalization: **pass**
- Formula/MW consistency: **pass**
- Paper formula agreement: **10/10**
- QA source grounding: **30/30**
- Manual-verification flags: **2** (RXN_013, RXN_014)
- Fabricated structures or values: **none found**
