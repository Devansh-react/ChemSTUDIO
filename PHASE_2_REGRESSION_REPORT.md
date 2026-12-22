# Phase 2 Regression Report: Multi-Candidate Prediction and Chemical Validation

**Status:** Phase 2 regression corrections complete — zero test failures.

**Repository:** `D:\Chem_Procress_studio`

**Branch:** `feature/ci-cd-pipeline`

---

## 1. Six Previous Failures and Updated Test Expectations

All six failing tests were updated to reflect the removal of `validate_reaction_product()` from the ReactionT5v2 prediction path. The old tests asserted carbon-count/atom-count rejection behavior that was intentionally removed.

| # | Test | Old Expectation | Updated Expectation |
|---|------|-----------------|---------------------|
| 1 | `tests/test_api_integration.py::test_rejected_product_is_not_reported_as_success` | `success: False` with `carbon_count_exceeded` warning | `success: False`, `prediction: None`, warning "Prediction service unavailable" (mock raises `PredictionAPIError`) |
| 2 | `tests/test_api_integration.py::test_llm_fallback_replaces_rejected_remote_prediction` | `success: True` with LLM fallback prediction "CC=O" | Renamed to `test_llm_fallback_no_longer_triggered_by_candidate_validation`; `success: False`, `prediction: None`, LLM not called |
| 3 | `tests/test_e2e_scenarios.py::test_invalid_remote_product_uses_validated_llm_fallback` | `success: True` with LLM fallback prediction "CC=O" | Renamed to `test_invalid_remote_product_no_longer_triggers_llm_fallback`; `success: False`, `prediction: None`, LLM not called |
| 4 | `tests/test_e2e_scenarios.py::test_rejected_product_without_fallback_is_persisted_as_failure` | `success: False` with `prediction == "COc1ccc(O)cc1"` | Renamed to `test_rejected_product_is_persisted_as_failure`; `success: False`, `prediction: None` |
| 5 | `tests/test_llm_fallback.py::test_llm_fallback_failure_is_reported_internally` | `prediction == "COc1ccc(O)cc1"` with `prediction_failure.stage == "llm_fallback"` | `prediction: None`, `status: "failed"`, `prediction_failure.stage == "remote_model"`, LLM not called |
| 6 | `tests/test_model_endpoint_integration.py::test_prediction_service_failure_is_distinct_from_invalid_chemistry` | `product_validation: False` via carbon-count rejection | `product_validation: False` via `validate_smiles()` rejecting "not a smiles" |

---

## 2. Mock Changes

### `_WrongProductPredictor` (in `tests/test_api_integration.py` and `tests/test_e2e_scenarios.py`)

**Before:** Returned `prediction = "COc1ccc(O)cc1"` — a chemically valid SMILES that previously passed `validate_smiles()` but was rejected by `validate_reaction_product()` carbon-count rules.

**After:** Raises `PredictionAPIError("No chemically valid candidate was returned by the model.")` — simulating the candidate validator rejecting all candidates, which causes `predict_reaction()` to return `status: "failed"`.

### `_InvalidProductPredictor` (in `tests/test_llm_fallback.py`)

**Before:** Returned `prediction = "COc1ccc(O)cc1"` with valid metadata.

**After:** Raises `PredictionAPIError("No chemically valid candidate was returned by the model.")`.

---

## 3. Files Changed

### Created
| File | Purpose |
|------|---------|
| `tools/prediction/candidate_validator.py` | Candidate-level validation module (`validate_candidate`, `validate_candidates`) |
| `tests/test_candidate_validator.py` | 37 tests for validation, deduplication, selection, metadata consistency |
| `PHASE_2_IMPLEMENTATION_REPORT.md` | Phase 2 implementation report |
| `PHASE_2_FINAL_REVIEW_REPORT.md` | Phase 2 final review report |
| `PHASE_2_REGRESSION_REPORT.md` | This report |

### Modified
| File | Change |
|------|--------|
| `agents/predictor.py` | Removed `validate_reaction_product()` call and associated carbon-count/atom-count rejection logic from `predict_reaction()` |
| `agents/verifier.py` | Removed `validate_reaction_product()` import and call; replaced with candidate validation result from `prediction_metadata`; falls back to `validate_smiles()` when candidate metadata absent |
| `tests/test_api_integration.py` | Updated `_WrongProductPredictor`; updated `test_rejected_product_is_not_reported_as_success`; replaced `test_llm_fallback_replaces_rejected_remote_prediction` with `test_llm_fallback_no_longer_triggered_by_candidate_validation` |
| `tests/test_e2e_scenarios.py` | Updated `_WrongProductPredictor`; replaced `test_invalid_remote_product_uses_validated_llm_fallback` with `test_invalid_remote_product_no_longer_triggers_llm_fallback`; replaced `test_rejected_product_without_fallback_is_persisted_as_failure` with `test_rejected_product_is_persisted_as_failure` |
| `tests/test_llm_fallback.py` | Updated `_InvalidProductPredictor`; updated `test_llm_fallback_failure_is_reported_internally` |
| `tests/test_model_endpoint_integration.py` | Updated `test_prediction_service_failure_is_distinct_from_invalid_chemistry`: mock server returns invalid SMILES "not a smiles" instead of "COc1ccc(O)cc1"; assertion checks `validate_smiles()` rejection |
| `tests/test_reaction_t5v2_config_and_health.py` | Updated test to expect enhanced candidate format with validation results |
| `tools/prediction/Rxn_predict_tool.py` | Already integrated candidate validation in prior Phase 2 work |

### Preserved (Untouched)
| File | Reason |
|------|--------|
| `tools/chemistry/RDKit_tool.py` | `validate_reaction_product()` still used by `_extract_product_smiles()` (LLM fallback — deferred) |
| `agents/predictor.py` (LLM fallback functions) | `_extract_product_smiles()` and `_predict_with_llm()` unchanged per Task 2 |
| `database/bm25_index.json`, `database/chroma/**` | Pre-existing dirty files, not modified |
| `test_pdf_SARS-CoV-2.pdf` | Pre-existing untracked file, not modified |

---

## 4. Structural Rejection Verification

The following rejection behaviors are verified by tests:

| Behavior | Test |
|----------|------|
| Malformed SMILES rejected | `test_prediction_service_failure_is_distinct_from_invalid_chemistry` — "not a smiles" fails `validate_smiles()` |
| RDKit sanitization failures rejected | `tests/test_candidate_validator.py::test_invalid_smiles_is_rejected` |
| Reactant-identical products rejected | `tests/test_candidate_validator.py::test_product_identical_to_reactant_is_rejected` |
| Invalid candidates cannot be selected | `tests/test_candidate_validator.py::test_no_valid_candidate_scenario` |
| No valid candidates = controlled failure | `tests/test_candidate_validator.py::test_no_valid_candidate_scenario`; `test_rejected_product_is_not_reported_as_success` |
| Valid products NOT rejected by carbon-count | `tests/test_rdkit_tool.py::test_plausible_oxidation_product_passes`; `tests/test_candidate_validator.py::test_multiple_valid_candidates_are_all_processed` |

---

## 5. Full Test Results

**Command:** `py -3.11 -m pytest -q`

**Summary: 423 passed, 8 skipped, 0 failed**

### Skipped Tests (8)

Pre-existing skips:
- Live Redis integration tests (conditionally skipped when `REDIS_TEST_URL` not configured)
- Opt-in live ReactionT5v2 tests (skipped without `REACTION_T5V2_LIVE_TEST=1`)

### Backend Service Verification

| Service | Status | Verification |
|---------|--------|-------------|
| PostgreSQL (5432) | Healthy | `pg_isready -U chemstudio -d chem_process_studio` → accepting connections |
| pgvector | Available | `SELECT extname, extversion FROM pg_extension WHERE extname = 'vector'` → `vector | 1.0.0` |
| Redis (6379) | Healthy | `redis-cli ping` → `PONG` |

Database and Redis integration tests executed successfully against the isolated test database (`chem_process_studio_test`).

---

## 5. Remaining Known Limitations

1. **`validate_reaction_product()` still used in one path:** `_extract_product_smiles()` in `agents/predictor.py` (LLM fallback — deferred per Task 2). The function was NOT deleted because it still has an active caller.

2. **LLM fallback triggering removed:** The LLM fallback was previously triggered by `validate_reaction_product()` rejection in `predict_reaction()`. That trigger is gone. The fallback code still exists but is no longer triggered by the ReactionT5v2 prediction path. Redesign is explicitly deferred.

3. **No persistence:** Candidate results remain in workflow memory and response metadata only. No `PredictionCandidate` ORM model, migrations, or persistence implemented (deferred to Phase 3).

---

## 6. Phase Boundary Confirmation

**Not started (deferred to Phase 3):**
- Product Ranker
- Dynamic ranking weights
- Literature-based candidate ranking
- Mechanism inference
- Confidence scoring or probability calibration
- PredictionCandidate ORM model
- Database migrations
- Candidate persistence
- Candidate-selection UI
- Docker image build
- Deployment

**Phase 2 regression verification complete.** All 423 tests pass with 0 failures. Stopped pending review and explicit approval before Phase 3.
