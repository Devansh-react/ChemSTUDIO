# Golden Dataset Extraction Report

Source paper: **"Insights into targeting SARS-CoV-2: design, synthesis, in silico studies and antiviral evaluation of new dimethylxanthine derivatives"**

- Journal: RSC Medicinal Chemistry, 2023, 14, 899–920
- DOI: `10.1039/d3md00056g`
- Received: 2 February 2023; accepted: 15 March 2023
- Local file: `tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf`
- SHA-256: `41d2d36686fc6d6adca31adb32ec93d2dfe5f5b4973f3931a23e8f25126a198e`
- Size: 6,513,066 bytes
- Pages: 22

The requested label was "test PDF SARS COVID 2". The only matching source in the
repository was `test_pdf_SARS-CoV-2.pdf`, which was used without replacement or
download. A byte-identical copy is preserved under `tests/golden_dataset/source/`.

## 1. Extraction method

1. The complete PDF text layer was extracted with `pypdf` page by page. Every
   page was kept in a page-delimited text file so that each extracted record can
   be traced to a 1-based PDF page number.
2. Pages 1–6 and 14–17 were rendered at high resolution and inspected visually.
   Pages 4–5 contain Schemes 1–3; pages 15–17 contain the Experimental section.
   Additional high-resolution crops were made for Scheme 3, compound 18 and
   compound 19 to distinguish the fused ring and keto/enol forms.
3. Reaction conditions were taken from both the scheme captions and the
   Experimental section. When the two disagree, both statements are retained.
4. Every structure was transcribed from the drawn scheme or from the systematic
   name and then validated with RDKit. No structure was invented to fill a gap.
5. Every stored source passage was checked against the corresponding PDF page
   text with whitespace-insensitive matching. This is necessary because the PDF
   text layer drops or inserts spaces around superscripts and italicized atoms
   (for example `M pro`, `C-8`, `often` for "of ten").

## 2. Paper structure

The paper contains three synthetic schemes and one in vitro evaluation section:

| Scheme | PDF page | Products | Chemistry |
|---|---|---|---|
| Scheme 1 | 4 | 3, 5, 6 | N7-alkylation of theophylline; C8 bromination |
| Scheme 2 | 5 | 9a, 9b | N1-alkylation of theobromine |
| Scheme 3 | 5 | 11a, 11b, 12a, 12b, 14, 15a, 15b, 17–19 | N7-alkylation, C8 SNAr, one-pot cyclization/tautomerization |

Supporting pages:

- PDF p. 6: chemistry discussion, including the mechanism for 17 → 18 → 19.
- PDF p. 7: docking results for 5, 9a, 9b and 19.
- PDF p. 11: molecular dynamics and MM-PBSA tables.
- PDF p. 12: antiviral activity against NRC-03-nhCoV.
- PDF p. 13: antiviral Table 3.
- PDF p. 14: enzyme inhibition Table 4, cytotoxicity and ProTox results.
- PDF p. 15: procedures for 3, 5, 9a and 9b.
- PDF p. 16: procedures for 12a, 12b, 14, 15a and 15b.
- PDF p. 17: procedure for 19.

## 3. Extracted reactions

`tests/golden_dataset/reactions.json` contains 15 reaction records. Thirteen are
fully validated; two are explicitly flagged for manual verification because they
are proposed, non-isolated intermediates.

| ID | Reactants | Product | Key conditions | Source page | Status |
|---|---|---|---|---|---|
| RXN_001 | 1 + 2 | 3 | K2CO3, KI, DMF, 80–100 °C, 8 h, 46% | 4 (Scheme 1), 15 (procedure) | validated |
| RXN_002 | 1 + 4 | 5 | NaH, KI, DMF, 80–100 °C, 12 h, 48% | 4 (Scheme 1), 15 (procedure) | validated |
| RXN_003 | 1 | 6 | Br2, NaOAc, HOAc, rt, 25 h | 4 (Scheme 1), 6 (text) | validated |
| RXN_004 | 7 + 8 | 9a | K2CO3 (scheme) / NaH (procedure), KI, DMF, 80–100 °C, 16–18 h, 74% | 5 (Scheme 2), 15 (procedure) | validated |
| RXN_005 | 7 + 4 | 9b | NaH, KI, DMF, 80–100 °C, 16–18 h, 27% | 5 (Scheme 2), 15 (procedure) | validated |
| RXN_006 | 6 + 10a | 11a | K2CO3, DMF, rt, 74 h | 5 (Scheme 3), 6 (text) | validated |
| RXN_007 | 6 + 10b | 11b | K2CO3, DMF, rt, 74 h | 5 (Scheme 3), 6 (text) | validated |
| RXN_008 | 11a + 2-chloroethylamine | 12a | K2CO3, DMF, 90 °C, 9 h, 17% | 5 (Scheme 3), 16 (procedure) | validated |
| RXN_009 | 11b + aniline | 12b | K2CO3, DMF, 80 °C, 12 h, 18% | 5 (Scheme 3), 16 (procedure) | validated |
| RXN_010 | 6 + 2 | 14 | K2CO3, DMF, 80 °C, 8 h, 53% | 5 (Scheme 3), 16 (procedure) | validated |
| RXN_011 | 14 + aniline | 15a | NaOAc, HOAc/DMF (2:1), 80 °C, 12 h, 71% | 5 (Scheme 3), 16 (procedure) | validated |
| RXN_012 | 14 + 4-fluoroaniline | 15b | NaOAc, HOAc/DMF (2:1), 80 °C, 12 h, 33% | 5 (Scheme 3), 16 (procedure) | validated |
| RXN_013 | 6 + 16 | 17 | NaH, DMF, 100 °C → 110 °C, 15 h; not isolated | 17 (procedure), 6 (mechanism) | **requires_manual_verification** |
| RXN_014 | 17 | 18 | In situ intramolecular SNAr under the same basic conditions; not isolated | 6 (mechanism) | **requires_manual_verification** |
| RXN_015 | 18 | 19 | Keto-to-enol tautomerization in the same pot; 40% | 6 (mechanism), 17 (procedure) | validated |

Each record also contains:

- canonical reactant and product SMILES (RDKit);
- full reagent/catalyst/solvent lists;
- structured conditions (base/additive, temperature, time, workup, yield, mp);
- the experimental procedure as reported;
- `source_page`, `source_reference`, `source_passage`, `source_passages` and
  `source_passage_pages`;
- product formula, molecular weight, paper formula and match flag;
- `validation_status` and `requires_manual_verification`.

## 4. Structure recovery and discrepancies

- **N7 versus N9 substitution.** Theophylline alkylation is N7 in the paper.
  An early draft placed the alkyl group on N9; this was corrected and checked
  against the purine ring drawing and the reported NMR patterns.
- **Theobromine alkylation.** Compounds 9a/9b are N1-alkylated theobromines.
  Their SMILES use `CN1C=NC2=C1C(=O)N(alkyl)C(=O)N2C`, not a theophylline core.
- **Scheme 2 base discrepancy.** Scheme 2 says K2CO3 for 9a and NaH for 9b,
  while the Experimental general procedure says NaH for both. Both statements
  are stored; RXN_004 documents the discrepancy instead of silently choosing one.
- **Compound 19 tautomer.** The isolated product is the enol form. The paper's
  1H NMR reports one CH2 at 4.71 ppm, one ethylenic H at 8.06 ppm and an OH at
  10.61 ppm. The SMILES encodes the enol (`...CC=C(O)N...`) and matches the
  reported formula C16H16N6O5S (MW 404.40).
- **Compound 18.** The keto intermediate is not isolated. Its structure is
  derived from the mechanism text and Scheme 3 connectivity and is flagged.
- **Compound 17.** The N-alkylated intermediate is not isolated; it cyclizes in
  situ. Its structure is derived from the drawn Scheme 3 connectivity and is
  flagged.
- **Missing experimental procedures.** The paper cites refs. 53 and 54 for
  intermediates 11a/11b and compound 6 rather than reproducing their
  procedures. RXN_003, RXN_006 and RXN_007 therefore use the scheme conditions
  and explicitly say so.
- **Ring nomenclature.** The paper uses both `pyrimido[1,2-f]purine` (p. 6) and
  `pyrimido[2,1-f]purine` (p. 17 and the compound 19 name). The record uses the
  systematic name printed with the compound 19 procedure and notes the
  inconsistency here rather than altering the paper's chemistry.

## 5. Retrieval questions

`tests/golden_dataset/retrieval_qa.json` contains 30 questions. Every question
has:

- a source page and section;
- an exact source passage that occurs on that page;
- a short expected answer;
- expected keywords;
- a difficulty label.

Distribution: 7 easy, 16 medium, 7 hard. Source pages: 1, 2, 4, 5, 6, 7, 11,
12, 14, 15, 16 and 17. All 30 passages passed the page-level validation check.

The questions cover paper aims, targets, assay formats, measured IC50 values,
selectivity indices, docking scores and residues, MM-PBSA, RMSD/RMSF,
synthetic procedures for 3, 5, 6, 9a/9b, 12a, 15a and 19, the 19 mechanism,
cytotoxicity, ProTox and the conclusion. No answer was inferred from outside
the paper.

## 6. Reproducibility

The extraction is reproducible from the preserved PDF and the JSON files. The
integrity and source-grounding checks are automated in:

```text
python -m pytest tests/test_golden_pdf_e2e.py -q -k dataset_is_source_grounded
```

Result on 2026-12-11: **1 passed**.

No external paper, database or web source was used to fill any reaction,
condition, structure or answer.
