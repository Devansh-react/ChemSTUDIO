# Phase 3 ProductRanker Workflow Verification Report

**Date:** 2026-12-24  
**Repository:** `D:\Chem_Procress_studio`  
**Audit type:** Read-only workflow verification (no source changes)  
**Golden dataset:** `tests/golden_dataset/reactions.json` (15 reactions)  
**Live model endpoint:** `http://127.0.0.1:8000` (`reactiont5v2-forward`, loaded, CPU)

---

## 1. Executive summary

This audit determines whether ProductRanker **controls the final prediction** in the ChemStudio backend or merely **calculates candidate rankings**.

**Finding:** ProductRanker is invoked as a workflow node, returns a reordered candidate list, and identifies a rank-1 candidate — but its selection is **never** passed to the verifier as the candidate to verify, and it is **never** used as the final API prediction. The verifier and the API response both use the **original Phase 2 post-validation selected candidate** (`state["prediction"]`), not the ProductRanker rank-1.

**Final verdict: RANKING ONLY** — ProductRanker calculates rankings (stored in `state["product_ranking"]` metadata) but does not affect the final prediction.

Key runtime evidence (15 reactions, canonical SMILES compared):
- Final prediction matches post-validation selection: **15 / 15**
- Final prediction matches ProductRanker top-1: **13 / 15**
- The 2 mismatches (RXN_006, RXN_013) are cases where ProductRanker re-ranked away from the model's selection, yet the final prediction stayed with the model's selection — proving ProductRanker does not control selection.

---

## 2. Actual workflow architecture

### 2.1 End-to-end execution path (code inspection)

| # | Stage | File | Function / method | Responsibility |
|---|-------|------|-------------------|----------------|
| 1 | FastAPI prediction endpoint | `api/routes.py` | `predict()` (line 164) | Receives request, builds state, runs supervisor, builds `PredictionResponse` |
| 2 | State construction | `graph/state.py` | `create_prediction_state()` | Initial `ReactionState`; `prediction_metadata=None`, `retrieved_context=[]`, `skip_human_review=True` |
| 3 | Supervisor orchestration | `agents/supervisor.py` | `SupervisorAgent.run()` (line 399) → `workflow.invoke()` | Compiles and runs the LangGraph `Command`-pattern graph |
| 4 | Workflow plan (prediction) | `agents/supervisor.py` | `plan()` (line 299) | Returns `["validator","retriever","pre_review","predictor","product_ranker","verifier","explainer"]` — **ProductRanker IS in the plan** |
| 5 | ReactionT5v2 inference | `tools/prediction/Rxn_predict_tool.py` | `ReactionPredictor.predict()` → `call_model()` → `_postprocess_t5v2()` | Calls live `http://127.0.0.1:8000`; returns 5 beam candidates with `model_rank`/`model_score` |
| 6 | Candidate postprocessing | `tools/prediction/Rxn_predict_tool.py` | `_postprocess_t5v2()` (line ~468) | Normalizes 5 candidates |
| 7 | Candidate validation + dedup | `tools/prediction/candidate_validator.py` | `validate_candidates()` | Validates, canonicalizes, deduplicates; selects best chemically-valid non-duplicate candidate → `selected_candidate` |
| 8 | Predictor agent | `agents/predictor.py` | `predict_reaction()` (line 147) | Returns `state["prediction"] = selected["smiles"]` and `state["prediction_metadata"]` (candidates, candidate_validation, selected_*) |
| 9 | ProductRanker agent | `agents/product_ranker_agent.py` | `product_ranker_agent()` (line 20) → `rank_candidates()` in `agents/product_ranker.py` (line 614) | **Reads** `prediction_metadata`/`retrieved_context`/`conditions`; **writes** `product_ranking`, `product_ranking_version`, `product_ranking_method`, `status="ranked"`. Does **not** write `prediction` |
| 10 | Verifier agent | `agents/verifier.py` | `verifier_agent()` (line 168) → `_verify_candidate_prediction()` (line 28) | Verifies `state["prediction"]` against `prediction_metadata` candidate metadata. Does **not** read `product_ranking` for selection |
| 11 | Explainer agent | `agents/explainer.py` | `explainer_agent()` (line 5) | Formats report; does **not** change `prediction` |
| 12 | API response builder | `api/routes.py` | `predict()` (line 288–309) | Returns `prediction=result.get("prediction")`, plus `validation_results`, `validation_scores`, `metadata` |

### 2.2 Supervisor plan / retry plans include ProductRanker

`agents/supervisor.py`:
- `plan("prediction")` → line 306: `"product_ranker"` between `"predictor"` and `"verifier"`.
- Predictor retry workflow (line 328–333): `["predictor","product_ranker","verifier","explainer"]`.
- Retriever retry workflow (line 335–342): `["retriever","pre_review","predictor","product_ranker","verifier","explainer"]`.

`utils/agent_registry.py` line 97–104: `"product_ranker"` registered with callable `product_ranker_agent`, no middleware.

### 2.3 What ProductRanker writes to state

`agents/product_ranker_agent.py` lines 157–163 (success path) and 131–155 (fallback path): the returned delta contains only:

- `product_ranking` (full ranked candidate list with `rank_position`, `final_score`, `factor_scores`)
- `product_ranking_version` (`"1.0.0"`)
- `product_ranking_method` (`"deterministic_factor_scoring_v1"`)
- `current_agent` (`"product_ranker"`)
- `status` (`"ranked"`)

It does **not** set `state["prediction"]`, `state["selected_candidate"]`, or anything the verifier reads for its selection decision.

---

## 3. ProductRanker invocation evidence

### 3.1 Is ProductRanker actually invoked?

**Yes (code inspection + runtime).**

- Code: `agents/supervisor.py` `plan()` includes `"product_ranker"` (line 306); `utils/agent_registry.py` registers it (line 97).
- Runtime: The audit script invoked `product_ranker_agent()` for all 15 reactions and every run returned a populated `product_ranking` (`product_ranking_present: true`, `ranking_method: deterministic_factor_scoring_v1`, `ranking_version: 1.0.0`). See `test-results/golden_product_ranker_audit.json`.

### 3.2 Does it return a reordered candidate list?

**Yes.**

ProductRanker excludes invalid (`chemical_valid=False` or `rejected=True`) and duplicate (`is_duplicate=True`) candidates, scores the eligible ones with 5 deterministic factors, and sorts by `final_score` descending, assigning `rank_position`.

Runtime proof of re-ordering (canonical SMILES):
- **RXN_006:** ProductRanker top-1 is model rank **4** (`...Nc2ccccc2...`), while the model's own rank-1 was a different fused-ring SMILES (`...Nc2cccc3ccccc23...`).
- **RXN_013:** ProductRanker top-1 is model rank **2** (`...C3CC(=O)N3c3ccc(S(N)(=O)=O)cc3...`), while the model's own rank-1 / post-validation selection was `...C3CC3...`.

So ProductRanker does produce a genuinely different ordering from raw model rank in at least these two reactions.

### 3.3 Does it identify a selected candidate?

**Yes** — `ranked_candidates[0]` has `rank_position == 1` and a `canonical_smiles`. But this is a *ranking* selection only; it is not promoted to `state["prediction"]`.

### 3.4 Is its selected candidate passed to the verifier?

**No.** (Code inspection + runtime)

- Code: `agents/verifier.py` `verifier_agent()` reads `state.get("prediction","")` (line 180) and `state.get("prediction_metadata")` (line 217). It never reads `state.get("product_ranking")`. `_verify_candidate_prediction()` validates the `output` (= `state["prediction"]`) against `prediction_metadata` candidate metadata.
- Runtime: In every reaction, `verifier_input` (the `state["prediction"]` the verifier received) equals the **post-validation selection**, not the ProductRanker top-1. For RXN_006 and RXN_013, `verifier_input != ranker_top1`. (See table below.)

### 3.5 Does the verifier receive the original model candidate instead?

**Yes.** The verifier receives `state["prediction"]`, which was set by the predictor agent to `selected["smiles"]` — i.e., the Phase 2 post-validation selected candidate (`prediction_metadata.selected_canonical_smiles`), not ProductRanker's rank-1.

### 3.6 Does the final API response use ProductRanker's selection?

**No.** `api/routes.py` `predict()` line 298–299: `success=...` and `prediction=result.get("prediction")`. `result["prediction"]` is the Phase 2 selection (unchanged by ProductRanker, verifier, or explainer). ProductRanker's output appears only as metadata (`product_ranking` in state), not as the `prediction` field.

### 3.7 Is the ranking result discarded or used only for logging/metadata?

**Used for metadata only.** `state["product_ranking"]`, `product_ranking_version`, `product_ranking_method` are populated and flow into the final state, but nothing downstream reads them to choose the prediction. `api/routes.py` does not include `product_ranking` in the response `metadata` dict (lines 288–293 only merge `prediction_metadata`, `document_ids`, `ingestion_results`, `retrieved_context`).

---

## 4. Candidate propagation analysis

Candidate identities tracked by **canonical SMILES** (not rank numbers) through each stage. Method: ran the real agent chain (`validator → retriever → pre_review → predictor → product_ranker_agent → verifier`) against the live `http://127.0.0.1:8000` model for all 15 golden reactions. Output: `test-results/golden_product_ranker_audit.json`.

### Stage definitions
| Stage | Source | What is recorded |
|-------|--------|------------------|
| ReactionT5v2 top-1 | `prediction_metadata.candidates[0]` | canonical SMILES of raw model rank-1 |
| Post-validation selection | `prediction_metadata.selected_canonical_smiles` | canonical SMILES of candidate validator's pick |
| ProductRanker top-1 | `product_ranking.candidates[0]` | canonical SMILES of ranker's rank-1 |
| Verifier input | `state["prediction"]` just before verifier | canonical SMILES the verifier actually verifies |
| Final API prediction | `state["prediction"]` at end of workflow | canonical SMILES returned by the API |

### Propagation rule observed (all 15 reactions)

```
prediction (set by predictor)  ==  post-validation selection
                                            |
                                    ProductRanker runs, writes product_ranking ONLY
                                            | (prediction NOT touched)
                                    verifier verifies state["prediction"]
                                            | (prediction NOT touched)
                                    explainer formats report
                                            | (prediction NOT touched)
                                    API returns state["prediction"]
```

Therefore: **final API prediction == post-validation selection == ReactionT5v2 validator-selected candidate**, in every reaction. ProductRanker's rank-1 only matches when it happens to agree with the model's selection.

---

## 5. Fifteen-reaction comparison table

Full canonical SMILES compared. "Final == Ranker?" indicates whether ProductRanker controls selection.

| # | Reaction | Model top-1 (canonical SMILES) | Post-validation selection (canonical SMILES) | ProductRanker top-1 (canonical SMILES) | Verifier input (canonical SMILES) | Final API prediction (canonical SMILES) | Final == Ranker? | Final == Post-val? |
|---|----------|-------------------------------|---------------------------------------------|---------------------------------------|-----------------------------------|-----------------------------------------|------------------|--------------------|
| 1 | RXN_001 | `Cn1c(=O)c2c(ncn2CCNC(=O)c2ccccc2)n(C)c1=O` | `Cn1c(=O)c2c(ncn2CCNC(=O)c2ccccc2)n(C)c1=O` | `Cn1c(=O)c2c(ncn2CCNC(=O)c2ccccc2)n(C)c1=O` | `Cn1c(=O)c2c(ncn2CCNC(=O)c2ccccc2)n(C)c1=O` | `Cn1c(=O)c2c(ncn2CCNC(=O)c2ccccc2)n(C)c1=O` | Yes | Yes |
| 2 | RXN_002 | `Cn1c(=O)c2c(ncn2CCC(=O)Nc2ccc(S(=O)(=O)Nc3ncccn3)cc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 3 | RXN_003 | *(top-1 invalid/rejected; none)* | `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O` (model rank 2) | `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O` | `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O` | `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O` | Yes | Yes |
| 4 | RXN_004 | `Cn1cnc2c1c(=O)n(CC(=O)Nc1ccc(S(=O)(=O)Nc3ncccn3)cc1)c(=O)n2C` | same | same | same | same | Yes | Yes |
| 5 | RXN_005 | `Cn1cnc2c1c(=O)n(CCC(=O)Nc1ccc(S(=O)(=O)Nc3ncccn3)cc1)c(=O)n2C` | same | same | same | same | Yes | Yes |
| 6 | RXN_006 | `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O` (rank 1) | `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O` | `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O` (**rank 4**) | `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O` | `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O` | **No** | Yes |
| 7 | RXN_007 | `Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 8 | RXN_008 | `Cn1c(=O)c2c(nc(NCCCl)n2CC(=O)Nc2ccccc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 9 | RXN_009 | `Cn1c(=O)c2c(nc(Nc3ccccc3)n2CC(=O)Nc2ccc(F)cc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 10 | RXN_010 | `Cn1c(=O)c2c(nc(Br)n2CCNC(=O)c2ccccc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 11 | RXN_011 | `Cn1c(=O)c2c(nc(Nc3ccccc3)n2CCNC(=O)c2ccccc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 12 | RXN_012 | `Cn1c(=O)c2c(nc(Nc3ccc(F)cc3)n2CCNC(=O)c2ccccc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 13 | RXN_013 | `Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O` | `Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O` | `Cn1c(=O)c2[nH]c(C3CC(=O)N3c3ccc(S(N)(=O)=O)cc3)nc2n(C)c1=O` (**rank 2**) | `Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O` | `Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O` | **No** | Yes |
| 14 | RXN_014 | `Cn1c(=O)c2c(nc3n2CCC(=O)N3c2ccc(S(N)(=O)=O)cc2)n(C)c1=O` | same | same | same | same | Yes | Yes |
| 15 | RXN_015 | `Cn1c(=O)c2[nH]c(=O)n(-c3ccc(S(N)(=O)=O)cc3)c2n(C)c1=O` | same | same | same | same | Yes | Yes |

### Summary counts (runtime, canonical SMILES)
- Final prediction matches **post-validation selection**: 15 / 15
- Final prediction matches **ProductRanker top-1**: 13 / 15
- Final prediction matches **model top-1**: 14 / 15 (RXN_003's raw top-1 was invalid/rejected, so model_top1=None; final still matched post-validation selection)
- ProductRanker **re-ranked away** from model selection in: RXN_006 (rank 1 → ranker rank 4) and RXN_013 (rank 1 → ranker rank 2)
- In **both** re-ranked cases, the final prediction stayed with the **model/post-validation selection**, NOT the ProductRanker top-1 → decisive proof ProductRanker does not control selection.

### Runtime notes
- `retrieved_context` was empty for all 15 (this direct-inference path does not populate RAG), so ProductRanker's literature-support factor was unavailable and its weight was redistributed — consistent with the ranker's documented behavior; does not affect the selection-vs-ranking conclusion.
- Verifier returned `status: verified` and `product_valid: True` for all 15 reactions, operating on the post-validation selection.

---

## 6. API response verification

`api/routes.py` `predict()` builds `PredictionResponse` (lines 288–309):

```python
metadata = {
    **(result.get("prediction_metadata") or {}),
    "document_ids": result.get("document_ids", []),
    "ingestion_results": result.get("ingestion_results", []),
    "retrieved_context": result.get("retrieved_context", []),
}
...
return PredictionResponse(
    success=result["status"] == "completed" and bool(product_valid),
    prediction=result.get("prediction"),          # <- Phase 2 selection, NOT ProductRanker
    ...
    verification={"results": ..., "scores": ...},
    metadata=metadata,                             # <- product_ranking NOT included
    warnings=result.get("warnings", []),
)
```

Confirmed:
- **Final predicted product** = `state["prediction"]` = Phase 2 post-validation selection.
- **Alternative candidates** = `prediction_metadata.candidates` (all 5 raw candidates with validity/dup flags) — ProductRanker's *reordered* list is NOT exposed here.
- **ProductRanker result** = present only in internal `state["product_ranking"]`, **not** in `PredictionResponse.metadata`.
- **Verifier result** = `verification.results` / `verification.scores`, computed on `state["prediction"]` (the model selection), not on ProductRanker's rank-1.

---

## 7. Identified integration gaps

| Gap | File / function | Evidence | Impact |
|-----|-----------------|----------|--------|
| ProductRanker output never overrides `prediction` | `agents/product_ranker_agent.py` `product_ranker_agent()` (returns only `product_ranking` + status, never `prediction`) | Runtime: final == ranker only 13/15; RXN_006/RXN_013 final stayed with model selection | Ranker's preferred candidate is never verified or returned |
| Verifier does not consume `product_ranking` | `agents/verifier.py` `verifier_agent()` / `_verify_candidate_prediction()` (reads `prediction` + `prediction_metadata`, never `product_ranking`) | Code inspection | Ranker's top-1 is never subject to verification |
| API response omits ProductRanker ranking | `api/routes.py` `predict()` (metadata excludes `product_ranking`) | Code inspection | Client cannot see ranker's preferred candidate |
| ProductRanker has no retry / failure escalation | `agents/product_ranker_agent.py` (fallback preserves model order, no workflow retry) | Code inspection + PHASE_3 report limitation #1 | Silent degradation path exists but is by design (defensive) |

None of these gaps were modified during this audit (per restrictions).

---

## 8. Test execution results

| Suite | Command | Result |
|-------|---------|--------|
| ProductRanker unit + agent | `py -3.11 -m pytest tests/test_product_ranker.py tests/test_product_ranker_agent.py -q` | **30 passed** |
| Supervisor workflow | `py -3.11 -m pytest tests/test_supervisor_workflow.py -q` | **13 passed** |
| Golden-dataset runtime audit (this audit) | `py -3.11 scripts/golden_product_ranker_audit.py` | **15 reactions processed** against live `http://127.0.0.1:8000`; canonical SMILES captured at each stage |

Notes: existing test suites pass. The runtime audit is new evidence produced for this verification (read-only; wrote `test-results/golden_product_ranker_audit.json` only).

---

## 9. Final verdict

**RANKING ONLY**

ProductRanker:
- ✅ Is invoked as a workflow node (supervisor plan, agent registry).
- ✅ Returns a reordered candidate list (excludes invalid/dups, scores 5 factors, assigns `rank_position`).
- ✅ Identifies a rank-1 selected candidate.
- ❌ Does **not** pass its selection to the verifier (verifier receives `state["prediction"]` = post-validation selection).
- ❌ Does **not** become the final API prediction (API returns `state["prediction"]`).
- ⚠️ Its output is stored only as `state["product_ranking"]` metadata and is not surfaced in `PredictionResponse`.

Decision basis: code inspection (verifier/predictor/API never read `product_ranking` for selection) **and** runtime canonical-SMILES evidence across all 15 golden reactions — final prediction matched post-validation selection 15/15 but matched ProductRanker top-1 only 13/15, with RXN_006 and RXN_013 conclusively showing the final prediction stayed with the model's selection even though ProductRanker ranked a different candidate first.

**To make ProductRanker control the final prediction**, the predictor/verifier/API would need to adopt `product_ranking.candidates[0]` (rank_position 1) as `state["prediction"]` and verify/return that instead — a change explicitly out of scope for this audit.

---

### Artifacts produced (read-only, no source changes)
- `scripts/golden_product_ranker_audit.py` — runtime audit harness
- `test-results/golden_product_ranker_audit.json` — per-reaction stage-by-stage canonical SMILES record
- `scripts/golden_comparison_prep.py` + `test-results/golden_comparison/golden_comparison_baseline.json` — ID-aligned baseline ready for independent-artifact differential comparison (differential deferred pending independent files)
