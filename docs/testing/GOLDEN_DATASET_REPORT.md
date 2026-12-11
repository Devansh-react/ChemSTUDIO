# Golden Dataset Report

## 1. Purpose

The Golden Dataset provides a fixed, source-grounded regression set for the
ChemStudio document pipeline. It is built only from the preserved

```text
tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf
```

and is used to test upload, PDF parsing, page/chunk construction, embeddings,
manifest activation, retrieval, citations, document isolation, re-upload,
repair, reindexing, deletion and prediction behavior.

The dataset does not contain generated reactions, guessed conditions or
unreferenced answers. Uncertain structures are marked as such.

## 2. Files

```text
tests/golden_dataset/
├── source/
│   └── test_pdf_SARS-CoV-2.pdf     6,513,066 bytes, SHA-256 41d2d3…
├── metadata.json                   source, paper, extraction and count metadata
├── reactions.json                  15 reaction records
├── retrieval_qa.json               30 source-grounded questions
├── extraction_report.md            how the paper was read and transcribed
├── validation_report.md            RDKit and source-grounding validation
├── retrieval_eval.py               deterministic QA-to-chunk labelling
└── evaluate_retrieval.py           standalone retrieval evaluation CLI
```

The standalone evaluation CLI is described in
`docs/testing/RETRIEVAL_EVALUATION_REPORT.md`.

## 3. Metadata

`metadata.json` records:

- the requested label, actual filename, repository path and preserved path;
- SHA-256, byte size, MIME type and 22-page count;
- PDF creation/modification metadata;
- paper title, authors, journal, year, volume, pages, DOI and dates;
- extraction method, RDKit version, page-numbering convention and
  canonicalization method;
- reaction/QA counts and known limitations.

## 4. Reactions

`reactions.json` contains **15 reactions**:

| Status | Count |
|---|---|
| Fully validated | 13 |
| `requires_manual_verification` | 2 (RXN_013, RXN_014) |
| Products with a paper formula | 10 |
| Paper formula matches | 10 / 10 |

Each record contains:

```json
{
  "reaction_id": "RXN_001",
  "reactants": ["theophylline", "N-(2-chloroethyl)benzamide"],
  "reactant_smiles": ["CN1C2=C(C(=O)N(C1=O)C)NC=N2", "..."],
  "canonical_reactant_smiles": ["...", "..."],
  "product": "...",
  "product_smiles": "...",
  "canonical_product_smiles": "...",
  "reagents": ["K2CO3", "KI"],
  "catalysts": ["KI"],
  "solvents": ["DMF"],
  "conditions": {
    "base": "K2CO3",
    "temperature": "80-100 °C",
    "time": "8 h",
    "yield": "46%"
  },
  "reaction_type": "N7-alkylation (SN2)",
  "mechanism": "SN2 ...",
  "experimental_procedure": "...",
  "source_page": 4,
  "source_reference": "Scheme 1 ...; experimental procedure ...",
  "source_passage": "...",
  "source_passages": ["...", "..."],
  "source_passage_pages": [4, 15],
  "validation_status": "validated",
  "requires_manual_verification": false,
  "product_formula": "C16H17N5O3",
  "product_molecular_weight": 327.34,
  "paper_formula": "C16H17N5O3",
  "formula_matches_paper": true
}
```

The record separates the scheme page from the experimental-procedure page so a
retrieved citation can point at the correct page.

## 5. Retrieval QA

`retrieval_qa.json` contains **30 questions**, within the required 20–30 range.

| Difficulty | Count |
|---|---|
| easy | 7 |
| medium | 16 |
| hard | 7 |

Question types:

- paper aims and target selection;
- SARS-CoV-2 biology (genome, Mpro, RdRp, RTC);
- assay formats and reference inhibitors;
- antiviral IC50 and selectivity index values;
- enzyme IC50 values;
- docking scores and interacting residues;
- MM-PBSA, RMSD and RMSF;
- synthetic procedures for 3, 5, 6, 9a/9b, 12a, 15a and 19;
- the 17 → 18 → 19 mechanism;
- cytotoxicity, ProTox and the conclusion.

Each question contains:

```json
{
  "question_id": "QA_009",
  "question": "What were the Mpro and RdRp IC50 values of compound 9a?",
  "expected_answer": "Mpro IC50 = 8.06 ± 0.34 μM; RdRp IC50 = 3.22 ± 0.12 μM.",
  "source_page": 14,
  "source_section": "Table 4 / 3.3.2. ...",
  "source_passage": "9a 8.06 ± 0.34 3.22 ± 0.12",
  "expected_keywords": ["8.06", "3.22", "Mpro", "RdRp"],
  "difficulty": "medium"
}
```

## 6. Deterministic retrieval labels

The PDF has no ready-made retrieval annotations, so labels are derived from the
exact stored source passage:

1. Ingest the PDF through the real API.
2. Reconstruct each page from its chunks in `chunk_index` order.
3. Locate the QA passage in the whitespace-normalized page text.
4. Label every chunk whose character span overlaps that passage.

This produced **30/30** labelled questions, each with exactly one relevant
chunk. The mapping fails loudly if a passage is missing; it never guesses a
label from keyword overlap. See `tests/golden_dataset/retrieval_eval.py`.

## 7. Validation summary

Command:

```text
python -m pytest tests/test_golden_pdf_e2e.py -q -k dataset_is_source_grounded
```

Result:

```text
1 passed, 7 deselected, 1 warning in 3.39s
```

Checks:

- PDF SHA-256 and page count match metadata;
- 26 unique structures parse with RDKit 2023.09.5;
- every stored canonical SMILES equals RDKit canonicalization;
- every product formula/MW equals RDKit calculation;
- 10/10 paper-reported formulas match;
- exactly RXN_013 and RXN_014 are flagged;
- 30/30 QA passages occur on their stated PDF pages;
- all question IDs, pages, keywords and difficulty labels are valid.

Full details are in `tests/golden_dataset/validation_report.md`.

## 8. How the dataset is used

| Test area | Assertion |
|---|---|
| Upload/parse | 22 pages and 89 chunks |
| Embeddings | 89 embeddings, dimension 384 |
| Manifest | one complete v1 manifest with 89 manifest chunks |
| Retrieval | all 30 questions map to an ingested chunk; hybrid retrieval returns scoped results |
| Citations | retrieved candidates carry document ID, filename, page and chunk ID |
| Duplicate upload | same checksum reuses the active index |
| Repair | deleting one embedding and reindexing restores exactly 89 |
| Isolation | a second user gets 404 for document, chunks and prediction |
| Invalid input | non-PDF extension/content type returns 415 |
| Deletion | deleted document is excluded from dense and sparse retrieval |
| Prediction | real `/predict` call; document-scoped retrieval; valid-SMILES check; honest failure when no model is reachable |

### Prediction verification

The Golden Dataset was also used to evaluate prediction behavior:

- **Real `/predict` E2E (RXN_004, local model):** HTTP 200, `success = true`,
  valid RDKit SMILES, `confidence = null`; the returned product did not match
  the paper product.
- **All 15 reactions (direct model evaluation):** 2/15 predictions passed the
  reaction guard (RXN_004, RXN_005); 0/15 matched the paper product.
- **Default endpoint unavailable:** the API returned `success = false`,
  `prediction = null` and `Prediction service unavailable.` rather than
  fabricating a result.

Artifacts: `test-results/golden_prediction_e2e.json` and
`test-results/golden_prediction_evaluation.json`. The recorded E2E run used
`MODEL_TIMEOUT=180` and `REQUEST_TIMEOUT_SECONDS=300` because a cold local
inference exceeded the predictor's default 60-second read timeout.

## 9. Limitations

- Two proposed, non-isolated intermediates remain marked for manual review.
- Compound 6 and compounds 11a/11b rely on cited procedures not reproduced in
  the paper.
- The QA labels measure retrieval of the correct source chunk, not the fluency
  or correctness of a generated answer.
- The local reaction model (`flan-t5-mech-uspto-31k`) produced valid SMILES but
  matched the paper product for 0/15 Golden reactions; only 2/15 passed the
  reaction guard. No prediction-accuracy claim is made.
- When external LLM verifier/explainer providers are slow, `/predict` can exceed
  the 120-second request timeout. The E2E test isolates the reaction-model path
  with fast verifier/explainer fallbacks; the resulting `context_score = 0.0`
  and `mechanism_score = 0.5` are documented fallbacks, not real LLM scores.

No unrelated application functionality was changed to build this dataset.
