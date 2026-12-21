# PDF Analysis Report

## 1. Document identification

| Field | Value |
|---|---|
| Requested label | "test PDF SARS COVID 2" |
| Actual file | `test_pdf_SARS-CoV-2.pdf` |
| Preserved copy | `tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf` |
| SHA-256 | `41d2d36686fc6d6adca31adb32ec93d2dfe5f5b4973f3931a23e8f25126a198e` |
| Size | 6,513,066 bytes |
| Pages | 22 |
| MIME type | `application/pdf` |
| Journal | RSC Medicinal Chemistry, 2023, 14, 899–920 |
| DOI | `10.1039/d3md00056g` |
| Title | Insights into targeting SARS-CoV-2: design, synthesis, in silico studies and antiviral evaluation of new dimethylxanthine derivatives |
| Received / accepted | 2 February 2023 / 15 March 2023 |

The file is the only paper in the repository matching the requested source. It
was not replaced, re-downloaded or substituted. A byte-identical copy is kept
with the Golden Dataset, and the SHA-256 and page count are asserted by an
automated test.

## 2. Extraction and visual verification

- Text layer: `pypdf`, extracted page by page. 87,307 characters / 13,412
  whitespace-delimited words across 22 pages.
- Page text is complete enough to recover schemes, experimental procedures,
  tables and references, but the text layer has predictable artifacts:
  superscripts lose spaces (`M pro`, `IC 50`), italics occasionally merge words
  (`often` for "of ten", `ringto`), and compound labels are attached to adjacent
  words. All dataset checks therefore compare text with whitespace removed.
- Pages 1–6 and 14–17 were rendered and visually inspected. Scheme 3 and the
  compound 18/19 region were additionally cropped at high resolution so the
  fused ring, C8 substituent and keto/enol form could be checked.
- The paper contains no machine-readable reaction SMILES, so structures were
  transcribed from the drawings/names and validated with RDKit.

## 3. Page map

| PDF page | Printed page | Content |
|---|---|---|
| 1 | 899 | Title, abstract, introduction, author affiliations |
| 2 | 900 | Introduction: RTC, Mpro, RdRp, antiviral nucleosides |
| 3 | 901 | Rational design; xanthine scaffold; Fig. 1 |
| 4 | 902 | Fig. 2 design pathways; **Scheme 1** (3, 5, 6) |
| 5 | 903 | **Scheme 2** (9a, 9b); **Scheme 3** (11a,b–19); Results/Discussion start |
| 6 | 904 | Chemistry discussion; 17 → 18 → 19 mechanism; 19 NMR evidence; docking start |
| 7 | 905 | Docking: Mpro and RdRp interactions for 5, 9a, 9b, 19 |
| 8 | 906 | Docking interaction details and figures |
| 9 | 907 | RMSD/RMSF figures and analysis start |
| 10 | 908 | Mpro/RdRp molecular dynamics analysis |
| 11 | 909 | MD, MM-PBSA, Table 1 |
| 12 | 910 | MM-PBSA discussion; antiviral evaluation start |
| 13 | 911 | Antiviral **Table 3**; selectivity index discussion |
| 14 | 912 | Enzyme **Table 4**; cytotoxicity; ProTox; Conclusion |
| 15 | 913 | Experimental: instruments; 3, 5, 9a, 9b |
| 16 | 914 | Experimental: 12a, 12b, 14, 15a, 15b |
| 17 | 915 | Experimental: 19; in silico methods start |
| 18 | 916 | In silico methods (MD, MM-PBSA) |
| 19 | 917 | Biological methods (antiviral, enzyme assays) |
| 20 | 918 | References |
| 21 | 919 | References |
| 22 | 920 | References |

## 4. Chemistry recovered

The paper reports ten new dimethylxanthine derivatives and three synthetic
schemes.

**Scheme 1 (p. 4)** — theophylline 1 is N7-alkylated with 2 or 4 to give 3 or 5;
theophylline is C8-brominated to give 6.

**Scheme 2 (p. 5)** — theobromine 7 is N1-alkylated with 8 or 4 to give 9a or 9b.

**Scheme 3 (p. 5)** — 8-bromotheophylline 6 is N7-alkylated with 10a/10b to give
11a/11b, then C8-substituted by SNAr to give 12a/12b. Compound 6 also reacts
with 2 to give 14, which is C8-substituted with aniline or 4-fluoroaniline to
give 15a/15b. Compound 6 reacts with 16 under NaH/DMF at 110 °C; the resulting
intermediate 17 cyclizes in situ to 18 and tautomerizes to the isolated enol 19.

All 15 reaction records are in `tests/golden_dataset/reactions.json`. Thirteen
are validated; 17 and 18 are proposed non-isolated intermediates and are marked
`requires_manual_verification`.

## 5. Key reported results

These values were extracted from the paper and are represented in the QA set:

| Result | Value | Page |
|---|---|---|
| Antiviral IC50, compound 5 (NRC-03-nhCoV) | 38.39 μM | 12 |
| Antiviral IC50, compound 9a | 8.86 μM | 12 |
| Antiviral IC50, compound 19 | 16.01 μM | 12 |
| Selectivity index, 9a / 19 | ≈129 / ≈127 | 12 |
| Mpro IC50, 9a | 8.06 ± 0.34 μM | 14 |
| RdRp IC50, 9a | 3.22 ± 0.12 μM | 14 |
| Docking score, 9a vs Mpro | −17.52 kcal mol−1 | 7 |
| Docking score, 9a vs RdRp | −13.72 kcal mol−1 | 7 |
| MM-PBSA, Mpro–9a | −89.0 ± 1.1 kcal mol−1 | 11 |
| MM-PBSA, RdRp–9a | −84.6 ± 0.8 kcal mol−1 | 11 |
| RdRp RMSD / RMSF, 9a | 1.8 Å / 1.9 Å | 11 |
| Cytotoxicity | non-significant across NCI-60 subpanels | 14 |
| ProTox | class 3 (5), class 4 (9a, 19); LD50 300–598 mg kg−1 | 14 |

## 6. Discrepancies and omissions found

1. **Scheme 2 base for 9a.** The scheme says K2CO3; the Experimental general
   procedure says NaH for both 9a and 9b. Both are recorded.
2. **Ring nomenclature for 19.** The text uses `pyrimido[1,2-f]purine` on p. 6
   and `pyrimido[2,1-f]purine` in the compound 19 name on p. 17. The dataset
   uses the name printed with the procedure and records the inconsistency.
3. **Non-isolated intermediates.** 17 and 18 are drawn/proposed but not
   isolated or characterized; their structures are flagged.
4. **Cited procedures.** Compound 6 and compounds 11a/11b are prepared by cited
   methods (refs. 54 and 53); the paper does not reproduce them. The reaction
   records use the scheme conditions and state this limitation.
5. **Prediction model quality.** The default external reaction-model endpoint
   was unavailable, so the success path was verified with a local service
   (`flan-t5-mech-uspto-31k` at `http://127.0.0.1:7860`). The local model
   returned valid SMILES but matched the paper product for 0/15 reactions, and
   only 2/15 predictions passed the reaction guard. No prediction accuracy is
   claimed; the integration and honest-failure behavior are what the tests
   establish.

## 7. Conclusion

The PDF was successfully parsed into 22 source pages, a 15-reaction dataset and
a 30-question source-grounded QA set. Structural assignments are RDKit-valid and
agree with all 10 elemental formulas reported by the paper. The only uncertain
structures are the two explicitly flagged non-isolated intermediates.

Artifacts:

- `tests/golden_dataset/metadata.json`
- `tests/golden_dataset/reactions.json`
- `tests/golden_dataset/retrieval_qa.json`
- `tests/golden_dataset/extraction_report.md`
- `tests/golden_dataset/validation_report.md`
