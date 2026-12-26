# ChemStudio Final Prototype Verification Report

- **Date:** 2026-12-26
- **Branch:** `feature/final-prototype-verification` (based on merge commit `0d04cfa`; feature changes resident in the working tree at report time)
- **Environment:** Windows, Python 3.11 (`py -3.11`), FastAPI TestClient wired to PostgreSQL test database `chem_process_studio_test`
- **Live model service:** local ReactionT5v2 `uvicorn` service at `http://127.0.0.1:8001` (CPU; `/health`: `{"status":"ok","device":"cpu","models":{"forward":true,"retrosynthesis":false,"yield":false}}`; `/v1/models`: `reactiont5v2-forward` with `"loaded": true`)
- **Golden dataset:** `tests/golden_dataset/reactions.json` (15 reactions; unmodified)

---

## 1. Executive Summary and Acceptance-Criteria Verdict

The Final Prototype changes were implemented, exercised through a live ReactionT5v2 HTTP service, persisted to PostgreSQL, and verified through the API and feedback loop. No ReactionT5v2 weights, ProductRanker scoring formulas, verifier validation rules, or golden-dataset entries were changed. No new database table or migration was added.

### Acceptance criteria

| Criterion | Status | Evidence |
|---|---|---|
| Reaction submission, candidate generation, validation/ranking, honest verifier selection | **Met** | Live workflow test; golden audit final == ProductRanker rank-1 in 15/15 reactions; ranked-order selection and unverified fallback tests in default suite |
| Mechanism inference (SN1, SN2, oxidation, unknown/uncertain) with evidence/reasoning and separation from validation | **Met** | `agents/mechanism_inference.py`; 8 unit tests; live/golden workflow outputs carry `inference_only=True`, `not_validation=True` |
| Confidence and uncertainty assessment with separated signals and no uncalibrated probability | **Met** | `agents/confidence_assessment.py`; 9 unit tests; `calibrated_probability` is `None` and `not_a_probability=True` in 15/15 golden results; numeric `confidence` column/response not populated with a fabricated probability |
| Final prediction persistence, verification status, ranking/selection metadata, historical preservation, API compatibility | **Met** | `SupervisorAgent._store_final_prediction`; DB-backed persistence tests; no candidate table/migration; legacy rows remain readable/reviewable |
| User review (accept/reject/correct), feedback storage/retrieval, no automatic retraining | **Met** | `/feedback`, `/feedback/{run_id}`, `/predictions/{run_id}`, `/predictions/{run_id}/{prediction_id}`; 5 feedback API tests plus live prediction -> feedback cycle |
| Live end-to-end workflow through real ReactionT5v2 (verified, unverified, errors/fallback, API, DB, feedback) | **Met** | 3 opt-in live tests passed against `http://127.0.0.1:8001` |
| Re-run 15-reaction golden dataset and compare with baseline | **Met for backend baseline comparison**; independent differential comparison **not performed** (artifacts unavailable) | `test-results/final_golden_audit.json`, `test-results/final_golden_comparison.json`; baseline metrics in Section 9 |
| Full regression suite | **Met** | `560 passed, 11 skipped, 11 warnings in 126.14s` (all skips are documented opt-in/environment-gated tests) |

### Key outcomes

- Live workflow verified the full chain: input -> ReactionT5v2 -> candidate validation -> ProductRanker -> verifier -> mechanism inference -> confidence assessment -> explainer -> API -> PostgreSQL -> feedback, including forced unverified fallback and unavailable-model/invalid-SMILES error paths.
- Golden audit: 15/15 completed, 15/15 verified, 15/15 final predictions equal ProductRanker rank-1, 12/15 final canonical predictions match the expected product (`0.8000`). RXN_003, RXN_013, and RXN_015 remain incorrect (analyzed in Section 9).
- Model candidate metrics are unchanged from the documented backend baseline: Top-1 exact `0.0667`, Top-1 canonical `0.7333`, Top-3 canonical `0.8000`, Top-5 canonical `0.8667`; 75 candidates (64 valid, 11 invalid, 8 duplicates).
- Full default test suite: **560 passed, 11 skipped, 11 warnings in 126.14s**; focused new DB/API tests: **8 passed in 27.45s**; focused new unit tests: **17 passed in 0.84s**; live tests: **3 passed in 82.38s**.
- Honest limitation: `verification_status="verified"` means the selected candidate passed structural/provenance/product validation in the existing verifier — it is **not** proof of chemical correctness. RXN_013 was marked `verified` and `high` confidence while still being the wrong product.

**Overall verdict:** The Final Prototype engineering workflow and API/DB/feedback loop meet the stated acceptance criteria, with explicit scientific and operational limitations documented in Section 10. The independent differential comparison remains outstanding solely because the independent evaluation artifacts were not supplied.

---

## 2. Scope, Constraints, and Changes

### Preserved without modification

The following were intentionally not changed (verified with `git diff --name-only -- agents/verifier.py agents/product_ranker_agent.py tools/prediction tools/chemistry tests/golden_dataset`, which returned no files):

- ReactionT5v2 model weights/model service and `tools/prediction/**`
- ProductRanker scoring formula and thresholds (`agents/product_ranker_agent.py`)
- Verifier validation rules (`agents/verifier.py`)
- Golden dataset (`tests/golden_dataset/reactions.json`) — `git status --short -- tests/golden_dataset/` returned empty
- Database schema/migrations: **no `prediction_candidates` table was added**. The Phase 1 database design deliberately defers that table, and existing `tests/test_phase1_database_design.py` asserts its absence. Final persistence uses existing `predictions` columns (`prediction`, `confidence`, `prediction_mechanism`, `prediction_metadata` JSONB, `validation_results` JSONB, `warnings` JSONB, `model_name`, `model_version`, `attempt_no`).

### Modified files and rationale

| File | Change |
|---|---|
| `agents/supervisor.py` | Added `mechanism_inference` and `confidence_assessment` to the workflow plan and retry plans; added completion statuses; added `_store_final_prediction` after `confidence_assessment` while preserving predictor-time `_store_prediction` (attempt 1). |
| `agents/mechanism_inference.py` | **New.** Deterministic rule-based mechanism inference agent (`SN1`, `SN2`, `Oxidation`, `unknown`, `uncertain`) with evidence, reasoning, factor diagnostics, advisory user hint, and graceful failure. |
| `agents/confidence_assessment.py` | **New.** Non-probabilistic ordinal confidence/uncertainty assessment combining verification, ProductRanker score, raw model beam score, and structural validity with explicit indicators. |
| `graph/state.py`, `utils/schema.py` | Added state keys `mechanism_inference`, `confidence_assessment`, `confidence_level`; added statuses/agent names. |
| `utils/agent_registry.py` | Registered the two new agents. |
| `database/service.py` | Added optional `warnings` to `create_prediction`; added prediction/review retrieval helpers; added optional `workflow_run_id` to `add_audit_log`. |
| `api/routes.py` | Added `workflow_run_id`, `mechanism_inference`, `confidence_assessment` to `/predict` metadata; added feedback and prediction retrieval endpoints. |
| `api/auth_routes.py` | Added `reviews:read` and `reviews:write` to `DEFAULT_API_KEY_SCOPES`. |
| `schemas/request.py`, `schemas/response.py` | Added `FeedbackCreate`, `FeedbackResponse`, `PredictionSummary`. |
| `scripts/golden_product_ranker_audit.py` | Extended golden audit to run mechanism inference and confidence assessment, record latency, and emit `test-results/final_golden_audit.json` with richer metrics. |
| `tests/test_api_integration.py`, `tests/test_e2e_scenarios.py`, `tests/test_product_ranker_verification_integration.py`, `tests/test_supervisor_workflow.py` | Updated expectations for the extended workflow/persistence without weakening assertions. |
| `tests/test_mechanism_inference.py`, `tests/test_confidence_assessment.py` | **New.** 17 unit tests (8 + 9). |
| `tests/test_final_prediction_persistence.py`, `tests/test_feedback_api.py` | **New.** 8 DB-backed integration/API tests (3 + 5). |
| `tests/live/test_final_prototype_live.py` | **New.** 3 opt-in live end-to-end tests against the real ReactionT5v2 service. |

### Explicit non-goals honored

- No automatic retraining or feedback-driven model update was added; feedback is stored as audit/review records only.
- No unrelated deployment/infrastructure expansion; no frontend changes; no dataset edits.
- The legacy `/predict` response shape remains compatible (new metadata fields are additive).
- No model score was relabeled as a calibrated probability.

---

## 3. Final Workflow Architecture

The supervisor now plans the full workflow in this order:

```
validator
  -> retriever
  -> pre_review
  -> predictor          (ReactionT5v2 via HTTP, Candidate Validator, ProductRanker input metadata)
  -> product_ranker     (deterministic ranking)
  -> verifier           (verifies ranked candidates in order; selects first passing; honest fallback)
  -> mechanism_inference (inference only, not validation)
  -> confidence_assessment (non-probabilistic, signal-separated)
  -> explainer          (state-to-text only; does not alter prediction)
```

- Retry plans for `predictor` and `retriever` retries also include `mechanism_inference` and `confidence_assessment` before `explainer`.
- Completed statuses now include `mechanism_inferred` and `confidence_assessed`.
- **Historical row:** when the `predictor` step produces a prediction, `_store_prediction` stores attempt 1 with the Phase 2 prediction metadata (not marked `finalized`).
- **Final row:** after `confidence_assessment`, `_store_final_prediction` stores a new attempt row (attempt 2, or next attempt if earlier retries occurred) containing the post-verifier prediction and final metadata; `prediction_metadata["finalized"] = True`.
- Verification is honest: verified ranked candidates promote to `prediction`; if no ranked candidate passes, the original prediction is preserved with `verification_status="unverified"`, `selection_mode="ranked_fallback"`, and `fallback_used=True`. Legacy metadata without usable ranking continues through the preserved `legacy_verification` path.

### API traceability added

`POST /predict` (via `_build_prediction_response`) now includes additive metadata fields:

- `workflow_run_id`
- `mechanism_inference`
- `confidence_assessment`
- existing `product_ranking`, `product_ranking_version`, `product_ranking_method`, `original_prediction`, `selected_candidate`, `selection_metadata`, `verification_metadata`, `verification_status`

The top-level response fields (`success`, `prediction`, `confidence`, `mechanism`, `explanation`, `verification`, `metadata`, `warnings`) remain unchanged in name and type.

---

## 4. Final Prediction Persistence and Database Compatibility

### Storage design (no schema change)

The existing `predictions` table already provides `attempt_no` and JSONB metadata columns, so the final outcome is persisted as a second attempt row under the same workflow run:

| Stored field | Historical predictor row (attempt 1) | Final row (attempt 2+) |
|---|---|---|
| `prediction` | Predictor/validator-selected product | Final post-verifier product |
| `confidence` | Existing predictor value (None for ReactionT5v2) | **`None`** — no calibrated probability; ordinal level lives in metadata |
| `prediction_mechanism` | Request/predictor mechanism | Inferred mechanism label (`SN2`/`unknown`/`uncertain`/etc.) |
| `prediction_metadata` | Original Phase 2 metadata | Original metadata plus `original_prediction`, `selected_candidate`, `selection_metadata`, `verification_metadata`, top-level `verification_status`, `product_ranking`, `product_ranking_version`, `product_ranking_method`, `mechanism_inference`, `confidence_assessment`, `finalized: true` |
| `validation_results` | Predictor-time validation (if any) | Verifier `validation_results` (`product_validation`, `retrieved_context_validation`, `mechanism_validation`) |
| `validation_score` | Existing nullable column | Stored from `validation_scores["overall"]` when present; current verifier emits component scores (`context_score`, `mechanism_score`) rather than `overall`, so this column may remain `NULL` |
| `warnings` | Default empty/predictor warnings | Workflow warnings (including fallback warning when unverified) |
| `model_name` / `model_version` | Predictor model/version | Predictor model/version from metadata |

`confidence` is deliberately left `NULL` because the column has `CHECK (confidence BETWEEN 0 AND 1)` and would otherwise invite storing an uncalibrated score as a probability. The ordinal confidence level is stored in `prediction_metadata["confidence_assessment"]["confidence_level"]` (and returned in `/predict` metadata); retrieval endpoints expose summary fields such as `verification_status` and leave the numeric `confidence` value as stored (`NULL` for ReactionT5v2).

### Retrieval and compatibility

| Endpoint / helper | Behavior |
|---|---|
| `GET /predictions/{run_id}` | Returns all attempts ordered by `attempt_no`; requires `reviews:read` scope; owner-only |
| `GET /predictions/{run_id}/{prediction_id}` | Returns one attempt; requires `reviews:read`; validates run ownership and prediction-run relationship |
| `DatabaseService.get_predictions_for_run` | Ordered attempts for a run |
| `DatabaseService.get_latest_prediction_for_run` | Latest attempt for feedback snapshot fallback |
| Legacy prediction rows | Readable without final metadata; missing `prediction_metadata["verification_status"]` yields `verification_status: null` (not relabeled as verified) |

### Database-backed test evidence

Command:

```powershell
py -3.11 -m pytest -q --disable-warnings tests/test_final_prediction_persistence.py tests/test_feedback_api.py
```

Result:

```text
8 passed, 10 warnings in 27.45s
```

Coverage includes:

- Historical predictor attempt preserved unchanged; final row created at attempt 2 with full metadata/ranking/verification/mechanism/confidence and `confidence is None`
- Unverified final prediction persisted honestly (`finalized=True`, `verification_status="unverified"`, fallback selection metadata, failed `product_validation`)
- `_store_final_prediction` skips when no prediction exists
- Full `/predict` -> DB persistence -> `/predictions` retrieval -> `/feedback` -> `/feedback/{run_id}` cycle
- Accept/reject/correct mapping (`approve`/`reject`/`modify`), corrected-product validation, ownership/validation errors, scope enforcement, and legacy row readability/reviewability

Full suite also includes the existing Phase 1 database-design tests confirming no `prediction_candidates` table and no schema drift.

---

## 5. Mechanism Inference

### Implementation (`agents/mechanism_inference.py`, version `1.0.0`)

Deterministic, rule-based inference only — no LLM, no learned weights, no probabilities, and no mutation of prediction/validation/confidence. Outputs:

- `mechanism`: one of `SN1`, `SN2`, `Oxidation`, `unknown`, `uncertain`
- `confidence_level`: `high` / `medium` / `low` (inference confidence, not probability)
- `evidence`: list of detected structural/condition evidence strings
- `reasoning`: human-readable explanation, including competing-signal summaries when uncertain
- `candidate_scores`: per-mechanism `{score, reasons}` where scores are 0–100 evidence strength, explicitly not probabilities
- `factors`: detected leaving group, halide leaving group, substrate class, strong/weak nucleophile, polar aprotic/protic solvent, oxidant, alcohol reactant, product carbonyl
- `version`, `user_hint`, `hint_agreement`, **`inference_only: true`**, **`not_validation: true`**

### Decision rules

- Structural/condition inputs: RDKit SMARTS for sp3 C–Cl/Br/I leaving groups (plus sulfonate patterns), primary/secondary/tertiary substrate classification by heavy-atom neighbors, condition keyword checks for bases/nucleophiles/solvents, oxidant name or substructure checks, alcohol reactant SMARTS, product carbonyl SMARTS.
- Scoring starts at 0 and is clamped to 0–100:
  - SN2: primary/secondary substrate +30, leaving group +25, strong nucleophile/base +25, polar aprotic solvent +20; tertiary −40, polar protic −15.
  - SN1: tertiary substrate +35, leaving group +25, weak nucleophile +25, polar protic solvent +15; primary −40, strong nucleophile −20.
  - Oxidation: alcohol reactant +35, oxidant +35, product carbonyl +30; no alcohol −30, no oxidant −25.
- Outcome ordering:
  1. Best score `<= 0` -> `unknown` (`confidence_level="low"`).
  2. Best `>= 60` and gap to second-best `>= 20` -> that mechanism (`high`).
  3. Best `>= 40` and gap `< 20` -> `uncertain` (`low`, "competing signals").
  4. Best `>= 40` -> that mechanism (`medium`).
  5. Otherwise -> `uncertain` (`low`).
- A user mechanism hint (normalized SN1/SN2/oxidation when recognizable) is **advisory only**: it never overrides structural inference; `hint_agreement` records agreement or disagreement.
- Agent-node exceptions are caught, recorded as warnings, and returned as `unknown` without breaking prediction.

### Test and golden evidence

- `tests/test_mechanism_inference.py`: 8 tests covering SN2, SN1, oxidation, unknown, uncertain/mixed, advisory user hint, state-delta isolation (does not touch prediction/validation), and graceful failure. Combined unit command result: `17 passed, 8 warnings in 0.84s`.
- Golden audit inference distribution: `SN2` 10, `unknown` 1 (RXN_003), `uncertain` 4 (RXN_009, RXN_011, RXN_012, RXN_015); `SN1` 0 and `Oxidation` 0 because the golden dataset contains no SN1/oxidation reactions (those paths are covered by unit tests).
- All 15 golden results set `inference_only=True` and `not_validation=True`.
- Honest limitation: RXN_013 received `SN2` / `high` consistent with its reactants/base/DMF and the dataset's SN2 description, even though the final selected product is wrong — mechanism inference describes the reaction conditions/substrate and is not product-correctness validation.

---

## 6. Confidence and Uncertainty Assessment

### Implementation (`agents/confidence_assessment.py`, version `1.0.0`)

The assessment is **ordinal and non-probabilistic** (`confidence_level`: `high` / `medium` / `low` / `uncertain`). It never emits a calibrated probability: `calibrated_probability` is always `None` and `not_a_probability` is always `True`. The legacy numeric `confidence` state key is intentionally left untouched by `confidence_assessment_agent`; the DB numeric `confidence` column is stored as `None` for ReactionT5v2 predictions.

### Separated signals and weights

| Signal | Source | Weight | Mapping |
|---|---|---:|---|
| Verification | `state["verification_status"]` (`verified` vs `unverified`/missing) | 40 | Binary 100 if `verified`, else 0 |
| ProductRanker score | Selected candidate `final_score`, else ProductRanker rank-1 `final_score` | 25 | Heuristic 0–100 score as-is; zeroed if `all_factors_unavailable` |
| Model beam score | Selected candidate `model_score`, else metadata candidate by `selected_model_rank`, else model rank-1 | 20 | Relative 0–100 index from raw negative beam score (`100 + score*100`, clamped 0–100 for negative scores; 100 for `>= 0`) — explicitly not calibrated |
| Structural validity | RDKit parse/sanitize of final prediction SMILES | 15 | Binary 100 if parses, else 0 |

`raw_index` is the weighted 0–100 heuristic sum (`weights` sum to 100), exposed with `signal_scores`, `ranker_source`, `model_source`, and `score_spread`.

### Level assignment and uncertainty handling

- Thresholds on `raw_index`: `>= 70` high, `>= 45` medium, otherwise low.
- `narrow_candidate_score_spread` (rank-1 vs rank-2 `final_score` spread `< 5`) adds an uncertainty indicator and demotes high -> medium or medium -> low.
- Missing/unrecognized verification status -> adds `verification_status_missing` and forces `uncertain`.
- `unverified` verification -> adds `prediction_not_verified`, caps `raw_index` below 70, and forces the result to at most `low` (high/medium become low).
- Ranker fallback adds `ranker_fallback_used`.
- Failed RDKit parse adds `structural_validation_failed`; unavailable ranker factors add `ranker_factors_unavailable`.
- Unknown/uncertain mechanism inference adds `mechanism_uncertain_or_unknown` and demotes high -> medium / medium -> low.
- Exceptions are caught and return `uncertain` with an `assessment_error:*` indicator and warning; prediction is not broken.

### Test and golden evidence

- `tests/test_confidence_assessment.py`: 9 tests covering strong signals, unverified cap, independence of structural validity from reaction correctness, narrow spread demotion, mechanism cap, missing verification -> uncertain, unavailable ranker factors, ordinal-only state delta, and graceful failure.
- Golden audit confidence distribution: `high` 4 (RXN_004, RXN_006, RXN_013, RXN_014), `medium` 9, `low` 2 (RXN_003, RXN_009), `uncertain` 0.
- `confidence_calibrated_probability_leaks = 0`; `confidence_not_a_probability_true_count = 15`.
- Useful demonstration of honest behavior: RXN_003 receives `low` (not high) due to `narrow_candidate_score_spread` and `mechanism_uncertain_or_unknown`; RXN_015 has `mechanism_uncertain_or_unknown` and is demoted to `medium`. Conversely, RXN_013 remains `high` because all four signals are structurally strong even though the product is wrong — a disclosed limitation, not a calibrated correctness claim.

---

## 7. Human Feedback / Review Loop

Feedback is stored as a `HumanReview` record (`mode="post_prediction"`) linked to the workflow run and optionally to a specific prediction. **No automatic retraining or model mutation occurs.**

### Endpoints

| Method & path | Purpose | Required scope | Validation / security |
|---|---|---|---|
| `POST /feedback` | Create review/feedback for a run | `reviews:write` | Auth user must own run; optional `prediction_id` must exist and belong to the run; invalid IDs -> 400; missing/foreign run or prediction -> 404/403 |
| `GET /feedback/{run_id}` | List feedback/reviews for a run | `reviews:read` | Owner-only; ordered by creation time |
| `GET /predictions/{run_id}` | List stored prediction attempts for a run | `reviews:read` | Owner-only; ordered by `attempt_no` |
| `GET /predictions/{run_id}/{prediction_id}` | Retrieve one stored prediction attempt | `reviews:read` | Owner-only; prediction must belong to run |

Newly issued registration/login/default keys include `reviews:read` and `reviews:write` in `DEFAULT_API_KEY_SCOPES`. Keys created through `/auth/api-keys` receive the explicitly requested `scopes` (default request scope remains `["predict"]`), so callers must request feedback/prediction scopes on such keys.

### Decision mapping

| Client `decision` | Stored `HumanReview.decision` | Requirements |
|---|---|---|
| `accept` | `approve` | Optional comment |
| `reject` | `reject` | Optional comment |
| `correct` | `modify` | `edited_fields` must include corrected product under `"prediction"` (e.g. `{"prediction": "CC=O"}`), otherwise HTTP 400 |

### Audit snapshot and integrity

- If `prediction_id` is supplied, the feedback snapshot is built from that prediction; otherwise from the latest stored prediction for the run.
- `payload_snapshot` contains `prediction_id`, `prediction`, numeric `confidence` (null for T5v2), `verification_status`, `mechanism_inference`, and `confidence_assessment`.
- An audit log entry `feedback_submitted` is written with `resource_type="human_review"`, resource ID, `workflow_run_id`, `prediction_id`, original/mapped decisions, IP, and user agent.
- Feedback retrieval returns the stored review fields including `decision`, `mode`, `prediction_id`, `edited_fields`, `payload_snapshot`, and timestamps.
- Feedback does not create/delete prediction rows or retrain models (asserted in API and live tests).

### Test and live evidence

- 5 tests in `tests/test_feedback_api.py` pass as part of the 8-test DB/API command: full prediction->feedback cycle, reject/correct mapping, validation/ownership errors, scope enforcement, and legacy row readability/reviewability.
- Live test submits `accept` feedback for the verified RXN_006 prediction, verifies `decision="approve"`, `mode="post_prediction"`, prediction snapshot content, `/feedback/{run_id}` retrieval, and unchanged prediction row count.
- Live unverified test submits `reject` feedback for the unverified fallback and verifies the snapshot records `verification_status="unverified"`.

---

## 8. Live End-to-End Verification Through ReactionT5v2

### Service setup

- Port `8000` was occupied by an unrelated Docker container (`alpha-harness-nginx`); the local ReactionT5v2 FastAPI service was started on port `8001` from `C:\Users\DELL\Documents\GitHub\ReactionT5v2-ChemSTUDIO-model` with `REACTIONT5_LOCAL_FILES_ONLY=1`, `REACTIONT5_ENABLE_FORWARD=1`, `REACTIONT5_ENABLE_RETRO=0`, `REACTIONT5_ENABLE_YIELD=0` (single worker).
- Verified: `GET http://127.0.0.1:8001/health` returned `{"status":"ok",...}`; `GET /v1/models` returned `reactiont5v2-forward` loaded.
- Chemistry API calls were exercised through FastAPI `TestClient` wired to the PostgreSQL test database. Prediction calls used the real HTTP ReactionT5v2 adapter/service at `http://127.0.0.1:8001`. External LLM calls used only by context/mechanism validation and explanation were stubbed deterministically in the live test to keep the test repeatable; no reaction prediction or ranking path was mocked in the verified/unverified workflow tests.

### Command and result

```powershell
$env:REACTION_T5V2_LIVE_TEST = "1"
$env:REACTION_T5V2_ENDPOINT = "http://127.0.0.1:8001"
py -3.11 -m pytest -q --disable-warnings tests/live/test_final_prototype_live.py
```

```text
3 passed, 10 warnings in 82.38s (0:01:22)
```

### Test 1 — Live verified workflow: API -> DB -> retrieval -> feedback (`RXN_006`)

- Submitted golden RXN_006 reactants/conditions through `POST /predict`.
- Result: HTTP 200, `success=True`, final prediction canonical-equals expected `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O` (the ProductRanker-corrected candidate; Phase 2 raw selection was wrong).
- Verified response metadata: `verification_status="verified"`, `verification_metadata.status="verified"`, `selection_metadata.selection_mode="product_ranking"`, `fallback_used=False`, non-empty `product_ranking` and `selected_candidate`, selective ranking metadata/version, mechanism inference structure (`inference_only=True`, `not_validation=True`, evidence/reasoning/factors), confidence assessment structure (ordinal level, `not_a_probability=True`, `calibrated_probability=None`, four separated signal scores, weights sum 100, uncertainty indicators), and numeric `confidence` is not a string/fabricated level.
- Verified PostgreSQL state: `workflow_runs` row belongs to the authenticated user, `status="completed"`, `task_type="prediction"`; `workflow_steps` include all nine agents (`validator`, `retriever`, `pre_review`, `predictor`, `product_ranker`, `verifier`, `mechanism_inference`, `confidence_assessment`, `explainer`); `predictions` has sequential attempts starting at 1, historical predictor row lacks `finalized`, final row has `finalized=True`, final prediction equals API prediction, numeric `confidence` is `NULL`, mechanism label matches, model name/version match, final metadata contains ranking/selection/verification/mechanism/confidence, and `validation_results.product_validation=True`.
- Verified retrieval endpoints: `GET /predictions/{run_id}` returns all attempts with matching metadata and final row (`confidence=None`, `verification_status="verified"`); `GET /predictions/{run_id}/{prediction_id}` matches the final summary.
- Verified feedback: `POST /feedback` with `accept` returns 201 with `decision="approve"`, `mode="post_prediction"`, `prediction_id`, snapshot containing prediction/verification status/confidence assessment/mechanism inference; `GET /feedback/{run_id}` returns the created review; prediction row count unchanged (no retraining/mutation).

### Test 2 — Live unverified ranked fallback persisted honestly (`RXN_006`)

- After real ReactionT5v2 prediction, Candidate Validator, and ProductRanker ran, the verifier's ranked candidate check was deliberately forced to fail (`_verify_ranked_candidate` monkeypatched to return failure) to exercise the live unverified path.
- Result: HTTP 200, `success=False`, prediction preserved from original model output, `verification.status="unverified"`, `selection_metadata.selection_mode="ranked_fallback"`, `fallback_used=True`, `selected_candidate=None`, failure reason states no ranked candidate passed verification.
- Confidence: `confidence_level` in `{low, uncertain}`, `prediction_not_verified` indicator present, `calibrated_probability=None`; mechanism inference remains inference-only.
- Database: sequential attempts persisted, final row `finalized=True`, `verification_status="unverified"`, fallback metadata present, `product_validation=False`, `confidence=NULL`; retrieval endpoint reports `verification_status="unverified"`.
- Feedback: `reject` stored as `decision="reject"` with snapshot `verification_status="unverified"`.

### Test 3 — Error paths and API compatibility

- **Model service unreachable:** pointed adapter to `http://127.0.0.1:9`; `POST /predict` returned HTTP 200 structured failure (`success=False`, `prediction=None`, warning contains `"Prediction service unavailable."`) with all legacy response keys present (`success`, `prediction`, `confidence`, `mechanism`, `explanation`, `verification`, `metadata`, `warnings`); workflow run recorded and **zero** predictions persisted; elapsed well under test timeout.
- **Invalid reactant SMILES:** `POST /predict` with `"not a smiles"` returned structured failure with `prediction=None` and warning containing `"Invalid SMILES"`; no model call needed.
- Both paths preserve API contract compatibility rather than raising unhandled HTTP errors.

### Supplementary opt-in observation (pre-existing live adapter tests)

Running the pre-existing opt-in live adapter suite against the same service:

```powershell
$env:REACTION_T5V2_LIVE_TEST = "1"
$env:REACTION_T5V2_ENDPOINT = "http://127.0.0.1:8001"
py -3.11 -m pytest -q --disable-warnings tests/live/test_reaction_t5v2_live.py
```

Result: `1 failed, 5 passed, 1 warning in 9.56s`. The failure was `test_live_connection_failure_is_reported_as_structured_connection_error`: on this Windows host, connecting to an unused localhost port timed out (2s) and `requests.ConnectTimeout` was classified by the unchanged adapter's `except requests.Timeout` branch as `PredictionTimeoutError` instead of `PredictionConnectionError`. Neither `tests/live/test_reaction_t5v2_live.py` nor `tools/prediction/reaction_t5v2_adapter.py` was modified for this task; this is recorded as an environment-specific pre-existing observation and is not part of the default regression suite.

---

## 9. Fifteen-Reaction Golden Dataset Evaluation and Comparison

### Command and artifacts

```powershell
$env:REACTION_T5V2_ENDPOINT = "http://127.0.0.1:8001"
py -3.11 scripts/golden_product_ranker_audit.py
```

- Full per-reaction audit output: `test-results/final_golden_audit.json` (includes predictor/ranker/verifier/mechanism/confidence stages and timing).
- Baseline comparison artifact generated from this run and the existing baseline: `test-results/final_golden_comparison.json`.
- Baseline sources: `test-results/golden_comparison/golden_comparison_baseline.json` (derived from the Phase 2 run `test-results/phase2_full_golden_evaluation/full_golden_evaluation.json`), `test-results/phase2_full_golden_evaluation/full_golden_evaluation.json`, and `PHASE_2_FULL_GOLDEN_EVALUATION_REPORT.md`.
- Dataset integrity: `git diff --name-only -- tests/golden_dataset/` and `git status --short -- tests/golden_dataset/` returned empty; dataset unmodified.

### Model candidate metrics and candidate quality

| Metric | Backend baseline (Phase 2 run, endpoint 8000) | Final prototype audit (endpoint 8001) | Change |
|---|---:|---:|---:|
| Completed / errors | 15 / 0 | 15 / 0 | unchanged |
| Top-1 exact product match | 0.0667 (1/15) | 0.0667 (1/15) | 0 |
| Top-1 canonical match | 0.7333 (11/15) | 0.7333 (11/15) | 0 |
| Top-3 canonical match | 0.8000 (12/15) | 0.8000 (12/15) | 0 |
| Top-5 canonical match | 0.8667 (13/15) | 0.8667 (13/15) | 0 |
| Total candidates | 75 | 75 | 0 |
| Valid candidates / rate | 64 / 0.8533 | 64 / 0.8533 | 0 |
| Invalid candidates / rate | 11 / 0.1467 | 11 / 0.1467 | 0 |
| Duplicate candidates / rate | 8 / 0.1067 | 8 / 0.1067 | 0 |
| No valid candidate failures | 0.0 | 0.0 | 0 |

Candidate generation/validation is deterministic between the baseline and this run: all 75 candidate outcomes and counts are identical.

### Ranker selection, verification, and final accuracy

| Metric | Baseline / Phase 2 | Final prototype audit |
|---|---:|---:|
| ProductRanker rank-1 agreement with Phase 2 post-validation selection (`golden_comparison_baseline.json`) | 13/15 (baseline summary) | 13/15 |
| Baseline ProductRanker rank-1 == final audit ProductRanker rank-1 | — | **15/15** |
| Final audit post-validation selection == baseline Phase 2 selection | — | **15/15** |
| Final prediction == ProductRanker rank-1 | baseline workflow had no ranked-selection step | **15/15** |
| Selection mode | — | `product_ranking`: 15 |
| Verification status | Phase 2 had no ranked verification status | `verified`: 15, `unverified`: 0 |
| Unverified fallbacks | — | 0 |
| Final canonical accuracy | Phase 2 selection: 11/15 (0.7333) | **12/15 (0.8000)** |
| Ranker changed selection vs Phase 2 | — | RXN_006 (fixed), RXN_013 (changed, still wrong) |

### Mechanism inference and confidence distribution (15 reactions)

| Field | Counts |
|---|---|
| Mechanism | `SN2`: 10, `unknown`: 1 (RXN_003), `uncertain`: 4 (RXN_009, RXN_011, RXN_012, RXN_015); `SN1`: 0, `Oxidation`: 0 |
| Confidence level | `high`: 4 (RXN_004, RXN_006, RXN_013, RXN_014), `medium`: 9, `low`: 2 (RXN_003, RXN_009), `uncertain`: 0 |
| Calibrated probability leaks | 0 |
| `not_a_probability=True` | 15/15 |

The absence of `SN1` and `Oxidation` in the golden set reflects the dataset's reaction types (N-alkylations, SNAr-like/cyclization, bromination, keto-enol tautomerization); those two inference branches are covered by unit tests.

### Latency comparison

| Timing (ms) | Phase 2 report (`PHASE_2_FULL_GOLDEN_EVALUATION_REPORT.md`, endpoint 8000) | Phase 2 JSON artifact (`test-results/phase2_full_golden_evaluation/full_golden_evaluation.json`) | Final audit predictor time (endpoint 8001) | Final audit workflow chain* (endpoint 8001) |
|---|---:|---:|---:|---:|
| Mean | 9760.5 | 11446.9 | **8731.5** | 8997.1 |
| Median | 9416.4 | 10273.7 | **8264.6** | 8483.0 |
| Minimum | 6914.0 | 7946.7 | **6304.3** | 6505.7 |
| Maximum | 16100.9 | 19530.5 | **12983.7** | 13664.6 |

\*Workflow chain timing covers validator through confidence assessment in the audit script; it excludes API/DB/explainer overhead. Latency is from single 15-reaction runs on different local service instances/runs; it is recorded for comparison, not as a controlled benchmark or performance guarantee.

### Per-reaction results

`T1`/`T3`/`T5` = whether the raw ReactionT5v2 candidate canonical SMILES at that rank matches the expected canonical product. `Final match` = final API prediction canonical matches expected. `Verified` = verifier product validation status.

| Reaction | T1 | T3 | T5 | Final match | Verified | Mechanism (inference) | Confidence (level / raw_index) | Predictor ms | Chain ms |
|---|---|---|---|---|---:|---|---|---:|---:|
| RXN_001 | yes | yes | yes | **yes** | verified | SN2 / high | medium / 95.79 | 12856.4 | 13664.6 |
| RXN_002 | yes | yes | yes | **yes** | verified | SN2 / high | medium / 96.31 | 9770.8 | 10018.5 |
| RXN_003 | no | no | no | **no** | verified | unknown / low | low / 85.77 | 6501.3 | 6680.8 |
| RXN_004 | yes | yes | yes | **yes** | verified | SN2 / high | high / 95.42 | 12983.7 | 13216.8 |
| RXN_005 | yes | yes | yes | **yes** | verified | SN2 / high | medium / 96.35 | 7896.5 | 8129.3 |
| RXN_006 | no | no | yes | **yes** | verified | SN2 / high | high / 90.83 | 6304.3 | 6505.7 |
| RXN_007 | yes | yes | yes | **yes** | verified | SN2 / high | medium / 95.29 | 7553.2 | 7777.0 |
| RXN_008 | yes | yes | yes | **yes** | verified | SN2 / high | medium / 94.66 | 8106.4 | 8394.3 |
| RXN_009 | yes | yes | yes | **yes** | verified | uncertain / low | low / 95.26 | 9088.3 | 9309.1 |
| RXN_010 | yes | yes | yes | **yes** | verified | SN2 / high | medium / 95.21 | 7623.5 | 7851.0 |
| RXN_011 | yes | yes | yes | **yes** | verified | uncertain / low | medium / 95.95 | 7145.1 | 7360.5 |
| RXN_012 | yes | yes | yes | **yes** | verified | uncertain / low | medium / 95.34 | 9023.1 | 9242.2 |
| RXN_013 | no | yes | yes | **no** | verified | SN2 / high | high / 94.81 | 8555.4 | 8777.2 |
| RXN_014 | yes | yes | yes | **yes** | verified | SN2 / medium | high / 96.25 | 8264.6 | 8483.0 |
| RXN_015 | no | no | no | **no** | verified | uncertain / low | medium / 94.71 | 9299.2 | 9547.1 |

### Scrutiny of RXN_003, RXN_013, and RXN_015

#### RXN_003 — C8 bromination (electrophilic aromatic substitution)

- **Expected:** `Cn1c(=O)c2[nH]c(Br)nc2n(C)c1=O` (8-bromotheophylline); conditions Br2 / NaOAc / HOAc.
- **Raw model output:** 5 candidates; only 2 are chemically valid. Rank 1 is invalid (`...c([I+])nc2n(C)c1=O.[O-2]`), rank 2 is phenyl substitution `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O`, rank 3 is sulfonamide substitution `Cn1c(=O)c2[nH]c(S(N)(=O)=O)nc2n(C)c1=O`, ranks 4/5 are invalid. **The expected brominated product is absent from all top-5 candidates.**
- **Ranker/verifier/final:** ProductRanker rank-1 is model rank 2 (phenyl substitution, `final_score=46.67`); verifier accepts the structurally valid rank-1 candidate and marks it `verified`; final canonical is `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O` (wrong).
- **Mechanism inference:** `unknown` / `low`, empty evidence — no halide leaving group and no oxidation/SN1/SN2 structural support; the user hint "Electrophilic aromatic bromination at C-8 of theophylline." normalizes to unmapped text and `hint_agreement=False`. This is an honest unknown for a mechanism outside the supported SN1/SN2/oxidation set.
- **Confidence:** `low` with `raw_index=85.77`; signals `{verification: 100.0, product_ranker: 46.67, model_beam: 95.51, structural_validity: 100.0}`; indicators `narrow_candidate_score_spread`, `mechanism_uncertain_or_unknown` (spread 2.0). The low level is appropriate given weak ranker support and unknown mechanism, even though structural verification passed.

#### RXN_013 — N7-alkylation (SN2) to proposed intermediate

- **Expected:** `Cn1c(=O)c2c(nc(Br)n2CCC(=O)Nc2ccc(S(N)(=O)=O)cc2)n(C)c1=O` (the proposed intermediate drawn in Scheme 3; dataset notes it is not isolated and has `requires_manual_verification: true`). Conditions NaH / DMF.
- **Raw model output:** 5 valid candidates: rank 1 cyclopropyl-substituted product, rank 2 cyclized amide product, **rank 3 = expected product**, rank 4 keto product, rank 5 de-bromo analog. The correct product is present at model rank 3.
- **Ranker/verifier/final:** ProductRanker places model rank 2 (cyclized amide, `final_score=81.24`) at rank 1 and the expected model-rank-3 candidate at ranker rank 2 (`final_score=74.24`). The verifier tests ranked candidates in order and selects rank 1, which passes structural/provenance validation; final canonical is `Cn1c(=O)c2[nH]c(C3CC(=O)N3c3ccc(S(N)(=O)=O)cc3)nc2n(C)c1=O` (wrong). This is an honest selection under the existing ranking rules; ProductRanker scoring was not changed.
- **Mechanism inference:** `SN2` / `high`, matching the dataset reaction type and the structural signals (primary alkyl chloride, NaH, DMF polar aprotic; strong base present); user hint `"SN2"` agrees (`hint_agreement=True`). Mechanism inference does not validate the selected product.
- **Confidence:** `high` with `raw_index=94.81`; signals `{verification: 100.0, product_ranker: 81.24, model_beam: 97.52, structural_validity: 100.0}`; spread 7.0 (`moderate_score_spread`), no uncertainty indicators. RXN_013 is the clearest evidence that structural/candidate verification plus high heuristic confidence does **not** establish chemical correctness.

#### RXN_015 — keto-to-enol tautomerization

- **Expected:** `Cn1c(=O)c2c(nc3n2CC=C(O)N3c2ccc(S(N)(=O)=O)cc2)n(C)c1=O` (enol form 19); single reactant in DMF at 110 °C.
- **Raw model output:** 5 candidates, 3 chemically valid (2 invalid, 0 duplicates); model rank 1 is `Cn1c(=O)c2[nH]c(=O)n(-c3ccc(S(N)(=O)=O)cc3)c2n(C)c1=O` (different connectivity from the expected enol form); the expected product is absent from all top-5 candidates.
- **Ranker/verifier/final:** ProductRanker rank-1 equals model rank 1 (`final_score=79.39`); verifier marks it `verified`; final canonical equals that wrong candidate.
- **Mechanism inference:** `uncertain` / `low` — the only signal is polar aprotic solvent (`SN2=20`, `SN1=0`, `Oxidation=0`); keto-enol tautomerization is outside the supported mechanisms; hint `"Keto-to-enol tautomeric shift..."` does not normalize to a supported label and `hint_agreement=False`.
- **Confidence:** `medium` with `raw_index=94.71`; signals `{verification: 100.0, product_ranker: 79.39, model_beam: 99.3, structural_validity: 100.0}`; indicator `mechanism_uncertain_or_unknown` (spread 10.04, `moderate_score_spread`) demoted high -> medium. The wrong final product still receives structurally driven medium confidence — another disclosed limitation.

#### RXN_006 (regression fix retained)

ProductRanker corrected the Phase 2 selection error: raw model rank 1 was the naphthyl-substituted candidate (wrong), but ProductRanker rank-1 is the expected phenyl candidate (present at model rank 4; duplicate at rank 5). Final prediction equals expected; `matches_post_validation_selection=False`, `matches_ranker_top1=True`. Model top-1/top-3 remain misses, Top-5 matches.

### Comparison limitations

- `test-results/golden_comparison/golden_comparison_baseline.json` is a backend-generated baseline, not an independent evaluation. The independent evaluation artifacts required for the differential comparison were not available; therefore `scripts/golden_comparison_prep.py --independent ...` / `golden_comparison_differential.json` was **not** produced. This is an explicit unmet external-dependency criterion.
- The golden audit does not invoke the explainer and runs with empty retrieved literature context (`retrieved_context_count=0`), so context validation is false; this mirrors the existing Phase 2 evaluation setup and does not affect candidate/ranking metrics.

---

## 10. Full Regression Results, Limitations, Unmet Criteria, and Verdict

### Test commands and exact results

| Scope | Command | Result |
|---|---|---|
| Full default regression suite | `py -3.11 -m pytest -q --disable-warnings` | **560 passed, 11 skipped, 11 warnings in 126.14s** |
| New mechanism + confidence unit tests | `py -3.11 -m pytest -q --disable-warnings tests/test_mechanism_inference.py tests/test_confidence_assessment.py` | **17 passed, 8 warnings in 0.84s** |
| New DB persistence + feedback API tests (PostgreSQL) | `py -3.11 -m pytest -q --disable-warnings tests/test_final_prediction_persistence.py tests/test_feedback_api.py` | **8 passed, 10 warnings in 27.45s** |
| New live end-to-end tests (hosted ReactionT5v2 at 8001) | `$env:REACTION_T5V2_LIVE_TEST="1"; $env:REACTION_T5V2_ENDPOINT="http://127.0.0.1:8001"; py -3.11 -m pytest -q --disable-warnings tests/live/test_final_prototype_live.py` | **3 passed, 10 warnings in 82.38s** |
| Golden 15-reaction audit | `$env:REACTION_T5V2_ENDPOINT="http://127.0.0.1:8001"; py -3.11 scripts/golden_product_ranker_audit.py` | 15/15 completed, 0 errors; summary written to `test-results/final_golden_audit.json` |
| Pre-existing opt-in live adapter tests (observation only) | `$env:REACTION_T5V2_LIVE_TEST="1"; $env:REACTION_T5V2_ENDPOINT="http://127.0.0.1:8001"; py -3.11 -m pytest -q --disable-warnings tests/live/test_reaction_t5v2_live.py` | 5 passed, 1 failed (Windows localhost connect-timeout classification; unchanged adapter/test) |

### Skipped tests in default suite

The 11 skipped tests are all intentional opt-in/environment-gated skips, not failures or weakened assertions:

- 6 pre-existing opt-in ReactionT5v2 live adapter tests (`tests/live/test_reaction_t5v2_live.py`) requiring `REACTION_T5V2_LIVE_TEST=1` and an endpoint
- 2 pre-existing Redis integration tests (`tests/test_redis_integration.py`) requiring `REDIS_TEST_URL`
- 3 new opt-in full-workflow live tests (`tests/live/test_final_prototype_live.py`) requiring `REACTION_T5V2_LIVE_TEST=1` and `REACTION_T5V2_ENDPOINT`

### Documented limitations

1. **Verification is not chemical truth.** `verification_status="verified"` reflects structural validation, candidate provenance/consistency, and existing verifier product-validation checks. In the golden audit the external context/mechanism LLM scores fell back to `context_score=0.0`, `mechanism_score=0.5` (mechanism validation threshold `>=0.50`), and `product_validation` depends on the structural path. RXN_003, RXN_013, and RXN_015 were all marked `verified` while wrong. The API never relabels unverified results as verified, and the report does not claim chemical correctness from structural validation.
2. **Golden-set scientific accuracy remains limited:** 12/15 canonical (`0.8000`); RXN_003 (expected absent from top 5), RXN_013 (correct candidate ranked 2 by ProductRanker), and RXN_015 (expected absent from top 5) remain wrong. ProductRanker scoring was not changed; this is an intrinsic limitation of the current model/ranker inputs.
3. **Confidence is heuristic and ordinal, not calibrated.** The 40/25/20/15 weights and thresholds are transparent heuristics; `raw_index` is explicitly not a probability (`calibrated_probability=None`, `not_a_probability=True`). High/medium confidence can accompany a wrong product (RXN_013 high; RXN_015 medium). No calibration study was possible or claimed.
4. **Mechanism inference scope:** deterministic heuristics support SN1, SN2, and alcohol oxidation only; other reaction classes return `unknown`/`uncertain` (as RXN_003 and RXN_015 did). It is inference only (`inference_only=True`, `not_validation=True`), depends on simple SMARTS/keyword checks (e.g., strong nucleophile/base keywords in conditions), and does not validate the predicted product. The golden set contains no SN1 or oxidation examples; those paths are unit-tested only.
5. **Golden audit context/explainer coverage:** the audit ran without retrieved literature context and without calling the explainer; live tests stubbed external LLM verification/explanation calls deterministically while keeping the ReactionT5v2 prediction, validation, and ranking path real. Real LLM-dependent explanation quality was not evaluated.
6. **Opt-in live tests are skipped in default CI-style runs** because they require an operator-provided model service; they were executed explicitly for this report against the local ReactionT5v2 service on port 8001 (port 8000 was occupied by an unrelated container).
7. **Latency values are observational**, from different local service instances/runs (8000 baseline vs 8001 final), not controlled benchmarks.
8. **Feedback retrieval is run-scoped** at the API level (`/feedback/{run_id}` with `prediction_id` attached and optionally supplied to `POST /feedback`); a dedicated prediction-only retrieval route is not exposed, though DB helpers exist (`get_human_reviews_for_prediction`).
9. **API key scopes:** new registration/login keys include `reviews:read`/`reviews:write`; keys created via `/auth/api-keys` with explicit scopes must include those scopes to use feedback/prediction endpoints.
10. **Pre-existing Windows opt-in adapter observation:** the unchanged live adapter test for connection failure classified a localhost connect timeout as timeout; no adapter/test change was made as it is outside this task's scope and not part of the default suite.

### Explicitly unmet criterion

- **Independent differential comparison:** not performed because the independent evaluation artifacts were not supplied. The backend baseline comparison (metrics, per-reaction candidate/ranking/selection) is complete; `golden_comparison_differential.json` remains pending external input.

### Artifacts produced / used

- `CHEMSTUDIO_FINAL_PROTOTYPE_VERIFICATION_REPORT.md` (this report)
- `test-results/final_golden_audit.json` (new full workflow golden audit with mechanism/confidence/latency)
- `test-results/final_golden_comparison.json` (baseline-vs-final comparison artifact)
- Existing baseline references: `test-results/golden_comparison/golden_comparison_baseline.json`, `test-results/phase2_full_golden_evaluation/full_golden_evaluation.json`, `PHASE_2_FULL_GOLDEN_EVALUATION_REPORT.md`
- New test modules: `tests/test_mechanism_inference.py`, `tests/test_confidence_assessment.py`, `tests/test_final_prediction_persistence.py`, `tests/test_feedback_api.py`, `tests/live/test_final_prototype_live.py`
- Extended audit script: `scripts/golden_product_ranker_audit.py`

### Final verdict

**Pass for the Final Prototype engineering scope.** The prototype now runs end-to-end through live ReactionT5v2, validates and ranks candidates, selects and honestly labels verification outcomes, persists both historical and finalized prediction rows without schema expansion, infers mechanisms with evidence and uncertainty flags separated from validation, computes a non-probabilistic confidence/uncertainty assessment with separated signals, exposes compatible API/retrieval/feedback endpoints, stores user accept/reject/correct feedback without retraining, and passes the full regression suite. The prototype must still be understood as a research prototype: 12/15 golden canonical accuracy, heuristic uncalibrated confidence, structural verification that is not a chemistry correctness proof, and the outstanding independent differential comparison.
