# Phase 2 Implementation Report: Multi-Candidate Prediction and Chemical Validation

**Status:** Phase 2 implementation complete.

**Repository:** `D:\Chem_Procress_studio`

**Branch:** `feature/ci-cd-pipeline`

**Objective:** Implement candidate-level chemical validation for multiple product candidates returned by the ReactionT5v2 model.

---

## 1. Summary of Changes

| Area | Outcome |
|------|---------|
| Candidate validator | New `tools/prediction/candidate_validator.py` with `validate_candidate()` and `validate_candidates()` functions for RDKit-based parsing, canonicalization, reactant duplicate detection, and deterministic deduplication/selection. |
| Predictor integration | `tools/prediction/Rxn_predict_tool.py` updated: `_postprocess_t5v2()` now runs candidate validation, selects the best chemically valid candidate, and reports candidate-level validation metadata. |
| Tests | New `tests/test_candidate_validator.py` with 30 unit/integration tests. Updated `tests/test_reaction_t5v2_config_and_health.py` to expect enhanced candidate format. |
| Phase boundaries | No ProductRanker, dynamic ranking, ORM model, migrations, UI, Docker build, or deployment changes. Candidate results kept in workflow memory and response metadata. |

---

## 2. Files Modified and Created

### Created

- `tools/prediction/candidate_validator.py` — Candidate-level validation module with `validate_candidate()` and `validate_candidates()`.
- `tests/test_candidate_validator.py` — 30 tests covering validation, processing, and workflow integration.

### Modified

- `tools/prediction/Rxn_predict_tool.py` — Added import of `validate_candidates`; rewrote `_postprocess_t5v2()` to run validation, deduplication, and selection; updated class docstring.
- `tests/test_reaction_t5v2_config_and_health.py` — Updated `test_reaction_predictor_routes_t5v2_requests_and_preserves_candidates` to expect enhanced candidate dicts with validation results.

### Preserved (untouched, pre-existing)

- `database/bm25_index.json`, `database/chroma/**` — pre-existing dirty files, not modified.
- `test_pdf_SARS-CoV-2.pdf` — pre-existing untracked file, not modified.

---

## 3. Implementation Details

### 3.1 Candidate Validator (`tools/prediction/candidate_validator.py`)

**`validate_candidate(product_smiles, reactant_smiles) -> dict`**

Validates a single candidate using RDKit via the existing `validate_smiles()` utility:

- **SMILES parsing:** Rejects empty/malformed SMILES; handles RDKit exceptions without crashing.
- **Canonicalization:** Generates canonical isomeric SMILES (stereochemistry preserved) via `validate_smiles()`.
- **Reactant/product comparison:** Detects if product canonical SMILES matches any reactant fragment (dot-separated multi-fragment support).
- **Basic chemical sanity:** Reuses `validate_smiles()` sanitization, radical electron, and atom-count checks.
- **No arbitrary rules:** No carbon-count, atom-count, or mechanism-based rejection rules introduced.

Returns:
```python
{
    "rdkit_parse_valid": bool,
    "canonicalization_valid": bool,
    "is_empty": bool,
    "is_reactant_duplicate": bool,
    "canonical_smiles": str | None,
    "reasons": list[str],
}
```

**`validate_candidates(candidates, reactants) -> dict`**

Processes all candidates independently:

1. Validates each candidate via `validate_candidate()`.
2. Preserves original `model_rank`, `smiles`, and `model_score`.
3. Retains invalid candidates with validation failures.
4. Deduplicates valid candidates by canonical SMILES, keeping the lowest `model_rank`.
5. Records duplicate ranks and original SMILES on the retained candidate.
6. Selects the lowest-rank valid non-duplicate candidate.
7. Returns `no_valid_candidate=True` when no candidate passes validation.

Returns:
```python
{
    "candidates": list[dict],  # enhanced with canonical_smiles, chemical_valid, validation_results, is_duplicate, duplicate_of_rank
    "selected_candidate": dict | None,
    "valid_candidates": list[dict],
    "invalid_candidates": list[dict],
    "duplicate_groups": dict[str, list[int]],
    "no_valid_candidate": bool,
}
```

### 3.2 Predictor Integration (`tools/prediction/Rxn_predict_tool.py`)

`_postprocess_t5v2()` now:

1. Normalizes candidates from the model response (same as before).
2. Calls `validate_candidates(normalized, reactants)` where reactants come from `original_smiles` or `canonical_smiles` in the request.
3. Raises `PredictionAPIError("No chemically valid candidate was returned by the model.")` when no valid candidate exists.
4. Selectes the validation result's `selected_candidate` (lowest-rank valid non-duplicate).
5. Adds candidate validation metadata to `prediction_metadata`:
   - `candidates_validated`, `candidates_invalid`, `candidates_duplicate` counts
   - `candidate_validation` with `no_valid_candidate` and `duplicate_groups`
6. Returns enhanced candidates (with validation details) in the `candidates` field.

Backward compatibility maintained:
- `prediction` field represents the selected valid product.
- `confidence` remains `None` (separate from raw model scores).
- Existing response fields preserved; candidate details added through `prediction_metadata`.
- RAG/retrieved_context is never sent to the model; RAG retrieval unchanged.

### 3.3 Workflow Integration

The integration point is `Rxn_predict_tool.predict()` → `_postprocess_t5v2()`, which is called by `agents/predictor.predict_reaction()`. The downstream `validate_reaction_product()` call in `agents/predictor.py` operates on the already-validated selected candidate. If no valid candidate exists, `PredictionAPIError` propagates to `predict_reaction()` which returns a `failed` status — downstream components do not treat the prediction as successful.

---

## 4. Candidate Data Structure

Each enhanced candidate contains:

```python
{
    "model_rank": 1,
    "smiles": "CC=O",
    "model_score": -0.12,
    "canonical_smiles": "CC=O",
    "chemical_valid": True,
    "validation_results": {
        "rdkit_parse_valid": True,
        "canonicalization_valid": True,
        "is_empty": False,
        "is_reactant_duplicate": False,
        "canonical_smiles": "CC=O",
        "reasons": []
    },
    "is_duplicate": False,
    "duplicate_of_rank": None
}
```

- Original model rank and raw score preserved.
- Original SMILES preserved; canonical SMILES stored separately.
- Validation results independent per candidate.
- Original model output never overwritten.

---

## 5. Test Execution Results

### New Tests: `tests/test_candidate_validator.py`

**30 passed, 0 failed, 0 skipped**

| Category | Tests |
|----------|-------|
| `validate_candidate` unit tests | Valid SMILES, invalid SMILES, empty SMILES, whitespace, canonicalization, stereochemistry preservation, reactant duplicate detection, multi-fragment reactants, substructure non-rejection, radical species, validation explanations |
| `validate_candidates` processing tests | Multiple valid, multiple invalid, mixed, exact duplicates, lowest-rank retention, ranks/scores preserved, invalid candidates retained in audit, no valid candidate, empty list, expected fields, duplicate metadata |
| Workflow integration tests | Multiple candidates from adapter, first valid selected, invalid first doesn't block later valid, no valid candidate produces failure |

### Regression Tests

| Suite | Result |
|-------|--------|
| `tests/test_predictor_tool.py` | 27 passed |
| `tests/test_prediction_pipeline.py` | 4 passed |
| `tests/test_rdkit_tool.py` | 23 passed |
| `tests/test_reagent_resolver.py` | 8 passed |
| `tests/test_pipeline_qa.py` | 30 passed |
| `tests/test_api_startup.py` | 1 passed |
| `tests/test_reaction_t5v2_adapter.py` | 48 passed |
| `tests/test_reaction_t5v2_config_and_health.py` | 27 passed (1 updated) |

### Full Suite (non-database tests)

The full suite was run; all failures are PostgreSQL connection errors (container not accessible) — pre-existing infrastructure issues unrelated to Phase 2 changes. All tests that don't require a database pass.

### `pip check`

No broken requirements found.

---

## 6. Known Limitations and Unresolved Issues

1. **PostgreSQL container unavailable:** The full test suite could not be completed because the local `chem-studio-postgres` container was not accessible during test execution. All database-dependent tests error with connection failures. This is an infrastructure issue, not a code issue.

2. **`validate_smiles` atom-count limit:** The existing `validate_smiles()` utility enforces a 300-atom limit (`MAX_ATOMS`). This is reused as-is; no new arbitrary limits were introduced.

3. **`validate_smiles` radical electron check:** Molecules with radical electrons are flagged as invalid by the existing utility. This is reused as-is.

4. **Downstream `validate_reaction_product` carbon counting:** The existing verifier in `agents/predictor.py` calls `validate_reaction_product()` which applies carbon-count and atom-count rules. These are pre-existing rules, not introduced in Phase 2. A candidate that passes `validate_candidate()` may still be rejected by `validate_reaction_product()`, triggering the LLM fallback path (existing behavior).

5. **No persistence:** Candidate results are kept in workflow memory and response metadata only. No `PredictionCandidate` ORM model, database migrations, or candidate persistence is implemented (deferred to Phase 3 per phase boundaries).

---

## 7. Phase Boundary Confirmation

**Not implemented in Phase 2:**
- Product Ranker or dynamic ranking weights
- Literature-based candidate ranking
- Mechanism inference
- Confidence scoring or probability calibration
- Prediction Candidate ORM model
- Database migrations or candidate persistence
- Candidate-selection UI
- Broad supervisor redesign
- Docker image build or deployment

**Phase 2 stopped at:** Candidate-level validation, canonicalization, deduplication, deterministic selection, and workflow memory/metadata integration. Work is paused here pending review and explicit approval for Phase 3.
