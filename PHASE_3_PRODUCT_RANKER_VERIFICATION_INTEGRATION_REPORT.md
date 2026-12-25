# Phase 3 ProductRanker–Verifier Integration Report

**Date:** 2026-12-25  
**Repository:** `D:\Chem_Procress_studio`  
**Branch:** `feature/phase-3-product-ranker-workflow-verification`  
**Prior commit:** `75d6aca` (ProductRanker workflow registration); current integration changes are **uncommitted** in the working tree.  
**Supersedes:** `PHASE_3_PRODUCT_RANKER_WORKFLOW_VERIFICATION_REPORT.md` verdict **RANKING ONLY** (that report remains as the pre-integration audit; this report records the implemented integration and its verification).

---

## 1. Executive summary

ProductRanker ranked candidates are now verified in ranking order, and the highest-ranked candidate that passes verification becomes the final API prediction. The prior **RANKING ONLY** gap is closed for the prediction workflow.

- **Workflow exercised live (15/15 reactions):** ReactionT5v2 → Phase 2 Candidate Validator → ProductRanker → Verifier → Final prediction.
- **Ranker order controls final output:** final prediction matched ProductRanker rank-1 in **15/15** live reactions (baseline: 13/15); all 15 were selected through `selection_mode="product_ranking"` and marked `verification_status="verified"`; **0** unverified fallbacks occurred.
- **RXN_006 regression fixed:** the ranker's model-rank-4 candidate (phenyl acetamide, matching the golden expected canonical product) became the verified final prediction, replacing model rank-1.
- **RXN_013 behavior changed, not fixed:** model rank-1 was replaced by the ranker's model-rank-2 candidate. Both the old and new final predictions differ from the golden expected canonical product (expected canonical is ranker rank position 2 / model rank 3). Verification passed because the selected candidate is structurally valid and provenance-consistent; **verification is not reaction-correctness validation**.
- **Golden top-1 canonical match:** **12/15 (0.8000)** after integration vs **11/15 (0.7333)** baseline (+1 reaction: RXN_006). Top-1 exact string match remains 1/15 (0.0667, raw-format artifact). RXN_003 and RXN_015 remain unresolved as before.
- **Tests:** full suite **535 passed, 8 skipped, 0 failed** in 108.54s with PostgreSQL/Redis running; focused integration/verifier/supervisor/ranker suites **82 passed**; DB-backed Phase 2 + API integration suites **31 passed**.
- **Phase 4 not started.** Phase 4 readiness is **conditional / not yet ready** pending persistence decisions, uncommitted changes, and a formal Phase 4 scope (detailed in §10–§11).

---

## 2. Requirements and constraints honored

| Requirement | Status | Evidence |
|---|---|---|
| Preserve order: ReactionT5v2 → Candidate Validator → ProductRanker → Verifier → Final Prediction | Verified | Live 15-reaction audit (`test-results/golden_product_ranker_audit.json`); supervisor plan + real ranker/verifier workflow test |
| Verifier receives ranked candidates in ranking order and tests each in order | Verified | `agents/verifier.py` ranked loop; `test_verifier_tests_ranked_candidates_in_order_and_selects_next_pass` |
| First ranked candidate that passes becomes final prediction | Verified | Live audit 15/15 rank position 1 selected; RXN_006/RXN_013 tests; passing-selection test |
| Preserve original model prediction and ranked alternatives | Verified | `original_prediction`, unmodified `prediction_metadata.candidates`, full `product_ranking`; tests and API metadata |
| Never silently mark unverified candidates verified | Verified | Fallback writes `verification_status="unverified"`, `product_validation=False`, explicit warning; API `success=False`; tests |
| Legacy compatibility when ranking metadata is absent | Verified | Legacy verifier tests + API fake-predictor test pass (31 DB integration tests; 535 total) |
| Additive selection/verification/ranking metadata in state and API response | Verified | `utils/schema.py`, `graph/state.py`, `api/routes.py`; focused API response tests + DB API test |
| Do not change ranker weights/scoring formulas, ReactionT5v2 weights, or dataset | Verified | `agents/product_ranker.py` untouched; `git status` only lists integration/test/harness files |
| No Phase 4 implementation, no unrelated architecture changes | Verified | No persistence/UI/DB migration/deployment edits; scope limited to integration, compatibility, tests, audit |

---

## 3. Modified files

| File | Change summary |
|---|---|
| `agents/verifier.py` | Added ranked-candidate verification/selection, provenance checks against source candidates, safe RDKit/error handling, ordered attempts, explicit fallback/unverified metadata, legacy path when ranking metadata is absent. |
| `utils/schema.py` | Added `original_prediction`, `selected_candidate`, `selection_metadata`, `verification_metadata`, `verification_status`; added `"unverified"` to allowed workflow statuses. |
| `graph/state.py` | Initializes the new verifier/selection state fields in `create_prediction_state()`. |
| `agents/supervisor.py` | Treats `"unverified"` as a completed verifier status so fallback proceeds to explainer/retry handling without being reported as verified. |
| `api/routes.py` | Extracted `_build_prediction_response()`; added `product_ranking`, `product_ranking_version`, `product_ranking_method`, `original_prediction`, `selected_candidate`, `selection_metadata`, `verification_metadata`, `verification_status` to additive response metadata and `verification.status`; legacy fields unchanged. |
| `scripts/golden_product_ranker_audit.py` | Records post-ranker/verifier selection, attempts, fallback, and verification metadata per reaction; fixed expected-canonical lookup; summary counts added. |
| `tests/test_product_ranker_verification_integration.py` | **New**, 16 focused regression tests (see §5). |
| `tests/test_phase2_candidate_integration.py` | Added DB-backed end-to-end RXN_006 test: ranker-selected candidate becomes API prediction, legacy metadata retained, additive metadata exposed, persisted run succeeds. |
| `tests/test_api_integration.py` | Extended legacy fake-predictor persistence test to assert legacy-compatible verification status/selection metadata and intact response behavior. |

**Untouched by this change:** `agents/product_ranker.py` (weights/scoring), `tests/golden_dataset/reactions.json`, ReactionT5v2 adapter/service, model weights, database models/migrations, frontend, CI/deployment configs.

**Generated/updated artifact:** `test-results/golden_product_ranker_audit.json` (git-ignored test result; live 15-reaction audit output).

---

## 4. Implemented behavior

### 4.1 Ranked verification and selection (`agents/verifier.py`)

1. Reads `state["product_ranking"]["candidates"]` **in list order**.
2. For each ranked record (enumerated position):
   - Requires valid `rank_position` matching the list position, valid `model_rank`, and non-empty `smiles`.
   - Requires `prediction_metadata.candidate_validation.no_valid_candidate is False` and a non-empty source candidate list.
   - Requires exactly one source candidate with the same `model_rank`.
   - Re-validates the ranked record and the source candidate with the Phase 2 structural checks (`chemical_valid=True`, `rejected=False`, `is_duplicate=False`, no `duplicate_of_rank`, structural validation flags, empty `reasons`, canonical SMILES consistency).
   - Requires ranked vs source consistency for `canonical_smiles`, `smiles`, and `model_score` (when present).
   - Re-runs RDKit `validate_smiles` (through `_safe_validate_smiles`) and requires its canonical SMILES to match.
   - Catches RDKit and verifier exceptions per candidate; records `error_type` and tries the next ranked candidate.
3. The **first passing candidate** is selected:
   - `state["prediction"]` becomes the selected candidate's `smiles`.
   - `state["selected_candidate"]` stores the candidate summary (rank position, model rank, SMILES/canonical, scores, factor scores, validity flags).
   - `state["selection_metadata"]` records mode `"product_ranking"`, attempts (in order, pass/fail/error), untested count, selected rank position/model rank, original and final predictions.
   - `state["verification_metadata"]` records status/mode/product validation/attempts/selected candidate/original and final prediction.
   - `state["verification_status"]` and `state["status"]` are `"verified"`.
   - `prediction_metadata` (original Phase 2 metadata, candidates, model-selected candidate) is **not rewritten**; `original_prediction` preserves the pre-verifier `state["prediction"]`.

### 4.2 Fallback behavior

When ranking metadata applies (ranking is present and either has candidates or source metadata has a `candidates` key) but **no ranked candidate passes** — including malformed ranking, empty ranked list, all-invalid/all-rejected candidates, RDKit errors, or verifier exceptions on all candidates:

- `state["prediction"]` is restored to `original_prediction` (the Phase 2 selected prediction).
- `verification_status="unverified"`, verifier return `status="unverified"`, `validation_results["product_validation"]=False`.
- `selected_candidate=None`; `selection_metadata.selection_mode="ranked_fallback"`, `fallback_used=True`, explicit `fallback_reason`; `verification_metadata.status="unverified"`.
- A warning is appended: `Product validation failed: <reason>; preserved original prediction as unverified fallback.`
- The supervisor treats `"unverified"` as a completed verifier state so retry/post-review middleware and explainer proceed; after retry exhaustion the workflow ends `status="completed"` while `verification_status` remains `"unverified"`. `api/routes.py` returns `success=False` because `product_validation` is false (the preserved prediction is still returned for audit).

### 4.3 Legacy compatibility

- No `product_ranking` (e.g., `None`, as in direct legacy verifier tests): selection mode `"legacy_verification"`; existing `_verify_candidate_prediction()` rules run unchanged; verified selection metadata is synthesized from the original metadata/prediction.
- `product_ranking` is present but empty and source metadata has no `candidates` key (API `_FakePredictor` path): ProductRanker returns empty ranking; verifier stays on the legacy verified path. Verified by the DB API persistence test and unit test.

---

## 5. Focused regression coverage

`tests/test_product_ranker_verification_integration.py` — 16 tests:

| Required case | Test |
|---|---|
| RXN_006 | `test_rxn_006_ranker_top1_becomes_verified_final_prediction`, `test_supervisor_workflow_returns_ranker_top1_as_final_prediction` |
| RXN_013 | `test_rxn_013_ranker_top1_becomes_final_prediction` |
| Ranked verification order / passing selection | `test_verifier_tests_ranked_candidates_in_order_and_selects_next_pass` |
| Fallback preserves original unverified | `test_ranked_fallback_preserves_original_prediction_as_unverified`, `test_supervisor_workflow_unverified_fallback_after_retry_exhaustion` |
| Invalid/duplicate exclusion | `test_invalid_and_duplicate_candidates_never_selected`, `test_all_invalid_and_all_rejected_candidates_fall_back_unverified` |
| Empty candidates | `test_empty_candidate_ranking_falls_back_unverified` |
| Missing ranking metadata / legacy compatibility | `test_missing_ranking_metadata_uses_legacy_candidate_verification`, `test_legacy_metadata_without_candidates_still_verifies_by_smiles` |
| Verifier / RDKit errors | `test_rdkit_error_on_first_ranked_candidate_tries_next`, `test_verifier_exception_on_rank1_tries_rank2`, `test_verifier_errors_on_all_candidates_fall_back_explicitly` |
| API selected candidate & metadata preservation | `test_api_response_exposes_selected_candidate_and_preserves_metadata`, `test_api_response_unverified_fallback_is_not_reported_as_success`, plus DB-backed `test_end_to_end_ranker_selected_candidate_becomes_api_prediction` and legacy API test |
| Legacy fake-predictor compatibility | `tests/test_api_integration.py::test_predict_end_to_end_with_persistence` |

RXN_006/RXN_013 test fixtures use real candidate SMILES from the live model run and the real ProductRanker agent; auxiliary LLM context/mechanism verifiers are stubbed only in unit/workflow tests, while the live golden audit ran the real verifier.

---

## 6. Test commands and results

Environment: Windows, `py -3.11` (Python 3.11), PostgreSQL/Redis containers running (`chem-studio-postgres`, `chem-studio-redis` started after Docker Desktop restarted), live ReactionT5v2 at `http://127.0.0.1:8000`.

| # | Command | Result |
|---|---|---|
| 1 | `py -3.11 -m pytest tests/test_verifier_candidate_validation.py tests/test_supervisor_workflow.py tests/test_product_ranker.py tests/test_product_ranker_agent.py tests/test_product_ranker_verification_integration.py -q` | **82 passed**, 10 warnings, 13.25s |
| 2 | `py -3.11 -m pytest tests/test_candidate_validator.py tests/test_pipeline_qa.py -q --disable-warnings` | **85 passed**, 10 warnings, 3.06s |
| 3 | `py -3.11 -m pytest tests/test_phase2_candidate_integration.py tests/test_api_integration.py -q --disable-warnings` | **31 passed**, 10 warnings, 35.91s |
| 4 | `py -3.11 -m pytest -q --disable-warnings` | **535 passed, 8 skipped**, 11 warnings, 108.54s |
| 5 | `py -3.11 scripts/golden_product_ranker_audit.py` | 15/15 reactions completed OK; summary written to `test-results/golden_product_ranker_audit.json` |

DB-dependent tests (#3) initially could not run while Docker Desktop was updating/restarting (`localhost:5432` refused); after Docker came back and the project containers were started (`docker start chem-studio-postgres chem-studio-redis`), all 31 passed. The 8 skipped tests in the full suite were not analyzed in this audit (prior phase reports also recorded 8 skips).

---

## 7. Golden 15-reaction evaluation

### 7.1 Setup

- Endpoint: `http://127.0.0.1:8000` (`/health` → `{"status":"ok","device":"cpu","models":{"forward":true,"retrosynthesis":false,"yield":false}}`).
- Artifact: `test-results/golden_product_ranker_audit.json`.
- Chain invoked: real validator → retriever (no docs; `retrieved_context=[]`) → pre_review → predictor (ReactionT5v2 + Phase 2 candidate validation) → real ProductRanker agent → real verifier. Explainer not invoked (confirmed it does not change `prediction`); supervisor retry middleware not invoked in this harness (direct agent chain, matching the prior audit).
- No RAG/literature context was used, so ProductRanker's `literature_support` factor was unavailable and weights redistributed exactly as in the baseline comparison; no ranker logic was changed.
- Validation results in the audit: `product_validation=True` **15/15**, `mechanism_validation=True` **15/15**, `retrieved_context_validation=False` **15/15** (expected with empty retrieved context and the verifier's context check; does not affect product `verification_status="verified"` or API `success`). `verification_status="verified"` **15/15**.

### 7.2 Before/after metrics

| Metric | Baseline (Phase 2 pre-integration) | After integration (live audit) | Change |
|---|---|---|---|
| Reactions evaluated / failed | 15 / 0 | 15 / 0 | — |
| Final prediction == ProductRanker rank-1 | 13/15 (0.8667) | **15/15 (1.0000)** | +2 |
| Final prediction == Phase 2 post-validation selection | 15/15 | 13/15 (RXN_006, RXN_013 differ) | expected effect of ranked selection |
| Verification mode | n/a (no explicit verification status) | `product_ranking` 15/15 | ranked selection active |
| Verified status / unverified fallbacks | n/a | 15 verified / 0 fallback | no fallback needed |
| Final prediction == golden expected canonical | **11/15 (0.7333)** | **12/15 (0.8000)** | **+1 reaction (+6.7 pp on this set)** |
| ProductRanker rank-1 == golden expected canonical | 12/15 (0.8000) | 12/15 (0.8000) | unchanged (ranker outputs identical) |
| Top-1 exact raw-string product match | 1/15 (0.0667) | 1/15 (0.0667) | unchanged |
| Raw candidate/eligibility total | 75 candidates (64 valid, 11 invalid, 8 duplicates) from baseline Phase 2 | 75 candidates; 56 eligible, 19 excluded by ranker (`excluded = 11 invalid + 8 duplicates`) | consistent |
| Baseline Phase 2 Top-3 / Top-5 canonical (raw model candidates) | 0.8000 / 0.8667 | not recomputed (ranker output identical; final selection is rank-1 only) | — |

ProductRanker rank-1 candidates matched the baseline ProductRanker rank-1 candidates **15/15**, confirming no scoring/ordering behavior changed between baseline and the integrated run.

### 7.3 Per-reaction outcome (baseline → after)

`Model top1 Y/N` = raw model rank-1 canonical equals golden expected canonical. `Ranker rank1` column shows model rank selected by ProductRanker at rank position 1 (Y/N = equals expected). `Baseline final` = Phase 2 post-validation selected canonical equals expected. `After final` shows selected model rank and expected match.

| Reaction | Model top1 Y/N | Ranker rank1 (model rank, expected?) | Baseline final expected? | After final (selected model rank, expected?) | Verification | Final changed? |
|---|---|---|---|---|---|---|
| RXN_001 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_002 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_003 | N | 2 (N) | N | 2 (N) | verified | unchanged |
| RXN_004 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_005 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| **RXN_006** | N | **4 (Y)** | N | **4 (Y)** | verified | **changed → expected** |
| RXN_007 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_008 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_009 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_010 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_011 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_012 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| **RXN_013** | N | **2 (N)** | N | **2 (N)** | verified | **changed → still not expected** |
| RXN_014 | Y | 1 (Y) | Y | 1 (Y) | verified | unchanged |
| RXN_015 | N | 1 (N) | N | 1 (N) | verified | unchanged |

### 7.4 Focused before/after details

**RXN_006 (improved)**

- Expected canonical: `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O`
- Baseline final (model rank 1): `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O` — not expected.
- Ranker order: model ranks `[4, 1, 2, 3]`; rank 5 is duplicate of rank 4 (excluded).
- After final (model rank 4, rank position 1, final score 70.19): `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O` — expected; verified; 1 attempt.

**RXN_013 (changed, not corrected)**

- Expected canonical: `Cn1c(=O)c2c(nc(Br)n2CCC(=O)Nc2ccc(S(N)(=O)=O)cc2)n(C)c1=O` (model rank 3, ranker rank position 2, score 74.24).
- Baseline final (model rank 1): `Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O` — not expected.
- After final (ranker rank-1 = model rank 2): `Cn1c(=O)c2[nH]c(C3CC(=O)N3c3ccc(S(N)(=O)=O)cc3)nc2n(C)c1=O` — also not expected; verified; 1 attempt.
- ProductRanker order: model ranks `[2, 3, 1, 5, 4]`.

**RXN_003 and RXN_015 (unchanged mismatches)**

- RXN_003: model top-1 invalid/rejected; ranker eligible set size 2 (3 excluded); selected model rank 2; expected product absent from candidates (per Phase 2 failure analysis).
- RXN_015: model rank 1 selected (score/order unchanged); expected product differs (keto-enol tautomer expected canonical not produced).

---

## 8. Verified vs assumed / unverified

**Verified by execution (this run):**
- Live 15-reaction workflow audit and before/after comparison above.
- 82 focused tests, 31 DB-backed integration tests, and full suite 535 passed / 8 skipped.
- RXN_006 API end-to-end behavior (stub ReactionT5v2 server, real workflow, real DB) including additive metadata and legacy metadata preservation.
- Legacy API compatibility and legacy verifier behavior.
- Fallback/unverified behavior including retry exhaustion and API `success=False`.
- Docker/PostgreSQL/Redis were running and DB-backed tests executed; `scripts/golden_product_ranker_audit.py` completed all 15 reactions and wrote its artifact.

**Verified by code inspection (not newly executed end-to-end):**
- `agents/product_ranker.py` unchanged (no weight/formula edits); dataset unchanged.
- Supervisor persists a `predictions` row when the predictor node runs (`_store_prediction`), i.e., **before** ProductRanker/Verifier. Therefore the `predictions.prediction` / `predictions.prediction_metadata` row reflects the Phase 2 selection, while the ranked selection/verification metadata exists in workflow state, API response, and (per `_complete_workflow_step`) full workflow-step snapshots. No new DB persistence test asserts the ranked final selection in the `predictions` table (the new DB test asserts the API response).
- Explainer does not modify `prediction` (skipped in golden audit per prior verification).

**Assumed / not verified:**
- **Independent evaluation artifacts** were not supplied; differential comparison against an independent evaluation remains unavailable/not performed.
- **Phase 4 scope** is not formally specified in repository docs found during this audit; the readiness assessment below uses the prior phase backlog (Phase 2 final review deferred list), engineering quality gates, and observed repo state. No Phase 4 implementation was started.
- **Scientific correctness beyond the 15-reaction golden set** was not evaluated. The golden audit ran without RAG context, so literature-support scoring and context verification were not exercised against retrieved evidence.
- **Full API-level live-model golden run** with explainer/supervisor retries was not performed; the golden audit invokes the real agent chain directly without supervisor retry middleware, and live API end-to-end tests use a stub ReactionT5v2 server. (The full test suite exercises supervisor retry/explainer with stubbed auxiliaries.)

---

## 9. Decisions affecting scientific validity and fallback behavior

1. **ProductRanker rank-1 is now authoritative for selection when it passes verification**, even when it disagrees with the model's own selected candidate. This is the intended workflow order change; it is deterministic and traceable, but it means ranking heuristics now directly influence final scientific output.
2. **Verification is not chemical ground truth.** Passing verification means the ranked candidate is structurally valid (RDKit), matches Phase 2 source candidate provenance, is non-duplicate/non-rejected, and is canonical-consistent. It does **not** establish that the product is the actual reaction product. RXN_013 demonstrates this: a verified final prediction can still differ from the golden expected product.
3. **RXN_013 changed from one incorrect product to another incorrect product** (model rank 1 → model rank 2) while RXN_006 moved to the expected product. Net expected-canonical top-1 match increased 11/15 → 12/15, but 3/15 expected mismatches remain (RXN_003, RXN_013, RXN_015).
4. **Fallback never relabels unverified output as verified.** On ranked failure, the original Phase 2 prediction is preserved as a convenience output only with `verification_status="unverified"`, `product_validation=False`, explicit fallback reason/warning, and API `success=False`. The supervisor completes so the user still gets an explanation/review signal; retry middleware can retry the predictor up to existing limits.
5. **Legacy behavior is preserved** when ranking metadata is absent (including API fake-predictor metadata lacking `candidates`); no existing clients that rely on the old verification path are silently moved to ranked selection.
6. **Raw beam/model scores and ranking scores are not confidence or calibrated probabilities.** `confidence` remains unchanged/unset for ReactionT5v2; ranking explanations are deterministic heuristic evidence, not probabilities.
7. **No changes to scientific components:** ReactionT5v2, Phase 2 validator rules, ProductRanker weights/factors, and the golden dataset are untouched.

---

## 10. Remaining Phase 3 components (audit)

Original Phase 3 backlog was captured in `PHASE_2_FINAL_REVIEW_REPORT.md` §6 ("deferred to Phase 3") plus ProductRanker known limitations in prior Phase 3 reports.

| Component | Status | Notes |
|---|---|---|
| ProductRanker deterministic scoring/ranking | ✅ Done (prior Phase 3, unchanged here) | `agents/product_ranker.py`; 5 factors, dynamic weight redistribution |
| ProductRanker workflow registration + plan/retry order | ✅ Done (commit `75d6aca`) | `agents/supervisor.py`, `utils/agent_registry.py`, `agents/product_ranker_agent.py` |
| Ranked verification + final selection + explicit fallback/status | ✅ Done (this task) | `agents/verifier.py`, state/schema, API response, tests, live audit |
| Dynamic ranking weights + literature-based ranking | ✅ Implemented (heuristic; literature unavailable without `retrieved_context`) | Uses existing retrieval only; no duplicate retrieval; no LLM decision-maker |
| Mechanism inference | ❌ Not implemented (remains deferred) | Predictor accepts optional mechanism; verifier validates mechanism; no inference added |
| Confidence scoring / probability calibration | ❌ Not implemented | No calibrated confidence; raw beam scores not confidence; rank scores not probability |
| `PredictionCandidate` ORM model / candidate persistence / migrations | ❌ Not implemented | `database/models.py` has `Prediction` + `prediction_metadata` JSONB only; no candidate table/migration |
| Persist ranked selection/verification metadata in `predictions` table | ❌ Gap found in audit | `SupervisorAgent._store_prediction` runs only at the predictor node, before ProductRanker/Verifier; DB `predictions` row holds Phase 2 prediction/metadata. Ranker/verifier metadata is returned via API and exists in state/workflow-step snapshots, not in the `predictions` row. No new persistence test asserts ranked final prediction in DB. |
| Candidate-selection / ranking UI | ❌ Not implemented | `frontend/streamlit_app.py` shows prediction, verification JSON, raw response; no candidate selector |
| ProductRanker retry middleware | ❌ Not implemented | On ranker exception, agent returns unscored model-order fallback with warning; workflow does not retry ranker |
| Ranker heuristic limits | Known limitation | Keyword/SMILES substring literature scoring (no substructure/semantic matching); condition scoring is field-presence based, not chemical appropriateness; model rank proxy; no DB persistence |
| Docker image build / deployment | ❌ Not done in this task | CI/deploy workflow files exist untouched; no build/deploy performed; Docker Desktop update only affected local test infrastructure |

---

## 11. Phase 4 readiness audit (no implementation started)

**Verdict: NOT READY (conditional).** The workflow-selection foundation is implemented and verified, but several prerequisites/gates are unresolved.

**Readiness enablers now verified:**
- Deterministic ranker output actually controls final prediction and API response; 15/15 live golden audit; RXN_006 improvement and honest RXN_013 disclosure.
- Explicit `verification_status` (`verified`/`unverified`), additive API metadata, preserved legacy compatibility, and fallback semantics.
- Full automated regression suite passes on live local infrastructure: **535 passed, 8 skipped** (including DB-backed API and Phase 2 integration tests).
- State/schema contracts are additive and documented in code; existing response fields and keys preserved (e.g., `tests/test_e2e_scenarios.py` verification key assertions pass).
- Local Docker/PostgreSQL/Redis infrastructure now healthy for development/testing.

**Gaps / blockers before Phase 4:**
1. **Persistence/audit gap:** ranked final selection and ranker/verifier metadata are not persisted in the `predictions` row (race with predictor-only `_store_prediction`), and there is no `PredictionCandidate` schema/migrations. Phase 4 must decide whether persistence is in scope and add migrations/tests accordingly.
2. **Uncommitted state:** integration changes are still uncommitted on the branch; no review/merge/CI evidence for this exact tree yet.
3. **Scientific accuracy limits:** 12/15 expected-canonical top-1 on the golden set; RXN_013 remains wrong after switching candidates; no calibrated confidence; verification checks structural/provenance integrity, not chemistry correctness. Any Phase 4 confidence/explanation feature must not conflate verification with correctness.
4. **No independent evaluation comparison:** differential comparison remains blocked on unavailable independent artifacts.
5. **No formal Phase 4 specification/acceptance criteria** found in repo docs; scope must be explicitly agreed before implementation.
6. **Non-blocking but open:** candidate/ranking UI, mechanism inference, threshold/weight tuning, ProductRanker retry policy, RAG-context golden evaluation.

**Recommendation:** Treat Phase 3 integration as complete for workflow selection scope after committing/reviewing these changes. Before starting Phase 4, (a) agree Phase 4 scope and acceptance criteria, (b) decide/implement persistence of ranked selection/verification metadata (and candidate persistence if in scope), (c) run RAG-enabled golden evaluation/differential comparison when artifacts are available, and (d) keep fallback/unverified and legacy-compatibility tests as mandatory regression gates. Do **not** start Phase 4 implementation until those decisions are made.

---

## 12. Artifacts and reproducibility

- Live audit output: `test-results/golden_product_ranker_audit.json` (summary: total 15, matches_ranker_top1 15, matches_post_validation_selection 13, matches_model_top1 12, matches_expected_canonical 12, verified 15, unverified_fallbacks 0, selection_modes `{"product_ranking": 15}`).
- Baseline comparison data: `test-results/golden_comparison/golden_comparison_baseline.json`; Phase 2 baseline evaluation: `test-results/phase2_full_golden_evaluation/full_golden_evaluation.json` and `PHASE_2_FULL_GOLDEN_EVALUATION_REPORT.md`.
- Prior pre-integration audit: `PHASE_3_PRODUCT_RANKER_WORKFLOW_VERIFICATION_REPORT.md` (verdict RANKING ONLY; now superseded by this report).
- Audit harness: `scripts/golden_product_ranker_audit.py` (live endpoint default `http://127.0.0.1:8000` via `REACTION_T5V2_ENDPOINT`).
- Reproduce:
  ```powershell
  py -3.11 scripts/golden_product_ranker_audit.py
  py -3.11 -m pytest tests/test_verifier_candidate_validation.py tests/test_supervisor_workflow.py tests/test_product_ranker.py tests/test_product_ranker_agent.py tests/test_product_ranker_verification_integration.py -q
  py -3.11 -m pytest tests/test_phase2_candidate_integration.py tests/test_api_integration.py -q
  py -3.11 -m pytest -q
  ```
