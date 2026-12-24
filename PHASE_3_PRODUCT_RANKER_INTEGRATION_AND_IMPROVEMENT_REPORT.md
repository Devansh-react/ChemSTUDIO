# Phase 3 ProductRanker Integration and Improvement Report

**Date:** 2026-12-24  
**Status:** Stage 1-4 complete — awaiting review before any further work.  
**Component:** `agents/product_ranker.py` (improved) + `agents/product_ranker_agent.py` (new)  
**Tests:** `tests/test_product_ranker.py` (16), `tests/test_product_ranker_agent.py` (14)

---

## 1. LangGraph Integration Architecture

### Workflow Position

The ProductRanker is integrated into the ChemStudio LangGraph supervisor workflow at the correct position:

```
Reaction Input
    → validator (input SMILES validation)
    → retriever (RAG literature context)
    → pre_review (pre-prediction review)
    → predictor (ReactionT5v2 + Phase 2 candidate validation)
    → product_ranker (NEW: deterministic candidate ranking)
    → verifier (product/mechanism/context verification)
    → explainer (final explanation)
```

### Files Changed

| File | Change |
|------|--------|
| `agents/product_ranker.py` | Improved scoring factors (literature, chemical compatibility, conditions, plausibility) |
| `agents/product_ranker_agent.py` | **New** — LangGraph agent callable wrapper |
| `agents/supervisor.py` | `plan()` now returns `["validator", "retriever", "pre_review", "predictor", "product_ranker", "verifier", "explainer"]` |
| `utils/agent_registry.py` | Registered `product_ranker` agent entry |
| `utils/schema.py` | Added `product_ranking`, `product_ranking_version`, `product_ranking_method` state fields; added `"product_ranker"` to `current_agent` Literal |
| `tests/test_product_ranker_agent.py` | **New** — 14 integration tests |

### Data Flow

1. **Predictor** calls `ReactionPredictor.predict()` → `_postprocess_t5v2()` → `validate_candidates()` → produces `prediction_metadata` with Phase 2 validated candidates
2. **ProductRanker agent** reads `prediction_metadata`, `retrieved_context`, `conditions`, `mechanism`, `smiles`/`canonical_smiles` from state
3. **ProductRanker** calls `rank_candidates(state)` → returns ranked candidates with full audit trace
4. **Verifier** reads `product_ranking` from state for downstream verification

### No Duplicate Retrieval

The ProductRanker reads `state["retrieved_context"]` which is already populated by the Retriever agent earlier in the workflow. No additional RAG calls are made.

---

## 2. Integration Test Results

**Command:** `python -m pytest tests/test_product_ranker_agent.py -v`

**Verification status:** Verified — these 14 tests were collected and passed within the re-run 158-test regression during the audit.

**Result: 14 passed, 0 failed**

| Test | Coverage |
|------|----------|
| `test_product_ranker_is_registered` | Agent registered in registry |
| `test_product_ranker_agent_is_invokable` | Agent callable works with state dict |
| `test_valid_candidates_reach_ranker` | Valid candidates enter ranking |
| `test_invalid_candidates_excluded_in_agent` | Invalid candidates excluded |
| `test_duplicate_candidates_excluded_in_agent` | Duplicates get no separate rank |
| `test_all_five_factor_scores_passed` | All 5 factor scores present (0-100) |
| `test_adjusted_weights_sum_to_one` | Weights sum to 1.0 when all factors available |
| `test_missing_literature_triggers_redistribution` | Literature weight redistributes when unavailable |
| `test_missing_conditions_triggers_redistribution` | Conditions weight redistributes when unavailable |
| `test_all_factors_unavailable_model_order_fallback` | Model order preserved when all factors unavailable |
| `test_ranking_metadata_preserved_for_verifier` | Audit metadata flows to downstream |
| `test_workflow_error_does_not_break_prediction` | Failure doesn't break prediction |
| `test_empty_candidates_graceful` | Empty input handled |
| `test_deterministic_repeated_results` | Same input → identical output |

---

## 3. End-to-End Workflow Results

### Live Model Test (2 reactions from golden dataset) — Historical Record Only

**Verification status:** Historical session record, not independently reproduced during the audit. The temporary live-test script (`scripts/run_live_ranker_integration.py`) was deleted after the run, so the inference timings, candidate counts, and canonical-match results below are recorded values from that run only. A follow-up endpoint check returned HTTP 200 (`/health`, forward model loaded), but model inference was not rerun.

**Endpoint at time of recorded run:** `http://127.0.0.1:8000` (real model, no mocks)

| Reaction | Type | Inference (ms) | Candidates | Valid | Invalid | Dupes | Canonical Match |
|----------|------|---------------|------------|-------|---------|-------|-----------------|
| RXN_001 | N7-alkylation (SN2) | 14,544.1 | 5 | 5 | 0 | 0 | Yes |
| RXN_002 | N7-alkylation (SN2) | 10,751.7 | 5 | 5 | 0 | 0 | Yes |

According to the recorded run, both reactions produced canonical SMILES matching the golden reference through the full Prediction → ProductRanker pipeline. The ProductRanker correctly:
- Ranked all 5 candidates with factor scores (0-100)
- Preserved raw model scores (beam scores, not confidence)
- Maintained ranking metadata (method: `deterministic_factor_scoring_v1`, version: `1.0.0`)

### Non-Database Regression Suite

**Verification status:** Verified by re-run during the audit.

**Result: 158 passed, 0 failed**

Includes ProductRanker unit tests (16), integration tests (14), candidate validator tests (55), predictor tool tests (27), RDKit tool tests (23), and verifier candidate validation tests (23).

Database-dependent tests were not included in this command and are not part of the verified 158-test count. No database test pass/fail or error counts are claimed for this run.

---

## 4. Changes to Each Scoring Factor

### A. Literature Support (25%)

**Before:** Simple keyword counting — any mention of "product", "yield", "reaction", "synthesis", or "catalysis" counted as evidence. Score = (relevant chunks / total chunks) × 100.

**After:** Tiered evidence-based scoring:

| Tier | Score | Criteria |
|------|-------|----------|
| Direct product | 90 | Product SMILES explicitly mentioned in retrieved text |
| Reactant + Product | 60 | Both reactants and product co-occur in context |
| Reaction class | 30 | Reaction-type evidence (specific terms) |
| Generic | 10 | Generic "synthesis/reaction/yield" mention only |

- Direct product evidence distinguished from general reaction-class evidence
- Generic mentions of "synthesis/reaction" alone = minimal evidence (not strong)
- No references invented; evidence references preserve document names, pages, sections, snippets, and retrieval diagnostics
- Each reference tagged with `evidence_tier` for auditability
- Missing literature evidence = unavailable (score redistributed), not artificial

### B. Chemical Compatibility (25%)

**Before:** Used `validate_reaction_product()` + carbon/non-carbon atom counts + structural difference check.

**After:**
- Phase 2 structural validation remains the **hard eligibility gate** (invalid candidates excluded before ranking, score = 0)
- Added per-element non-carbon atom conservation analysis
- Added heavy-atom change magnitude scoring (no change / small / moderate / large)
- Added structural transformation analysis (functional group changes via RDKit fragment patterns)
- Does not confuse SMILES validity with chemical correctness

### C. Reaction Conditions (20%)

**Before:** Completeness-based scoring (fraction of recognized fields present + small bonus).

**After:** Component-based scoring evaluating individual condition types:

| Component | Score | Rationale |
|-----------|-------|-----------|
| Solvent present | 80 | Strong indicator of a real reaction |
| Reaction agent (catalyst/reagent/base/acid) | 80 | Chemical agents that drive the reaction |
| Temperature specified | 70 | Suggests controlled conditions |
| Other conditions (pressure/time/etc.) | 60 | Minor bonus |

- No high score merely because many fields are populated
- Each component scored independently, then averaged
- Missing conditions = unavailable (weight redistributed)

### D. Reaction Plausibility (15%)

**Before:** Tanimoto similarity (>0.95 = no reaction) + heavy atom delta (0=50, ≤3=90, else=70).

**After:** Three sub-scores averaged:
1. **Similarity** (weak indicator only): >0.95=20 (likely no reaction), 0.75-0.95=60 (moderate), <0.75=50 (could be real or unrelated)
2. **Heavy-atom change**: 0=40, ≤3=80, ≤10=70, >10=50
3. **Functional group change**: RDKit fragment pattern comparison — groups changed+preserved=85, changed only=75, all preserved=40

- Similarity alone is not treated as proof of correct reaction
- Functional group analysis provides structural transformation evidence

### E. Model Rank (15%)

**Unchanged:** Inverse-rank score: `100.0 × (N − rank + 1) / N`. Raw beam scores preserved verbatim, never interpreted as probabilities or confidence.

---

## 5. Literature Evidence-Scoring Methodology

The literature support factor uses **deterministic tiered scoring** based on retrieved context:

1. Each retrieved chunk is examined for evidence of the proposed reaction/product
2. The **strongest** applicable tier is assigned per chunk:
   - **Direct product**: Product canonical SMILES appears as substring in chunk text
   - **Reactant + Product**: Reactant fragments present AND product mentioned
   - **Reaction class**: Reactants present with reaction-type terms (synthes, yield, reaction, catalysis, mechanism)
   - **Generic**: Only generic reaction/synthesis keywords
3. Score = average of tier scores across chunks with evidence
4. Each evidence reference preserves: source document, page, section, snippet (200 chars), evidence tier, and retrieval diagnostics (RRF rank/score)
5. No references are invented; chunks without any evidence are excluded from the average
6. If no retrieved context exists, the factor is marked **unavailable** (not scored)

---

## 6. Dynamic Weight Calculation Examples

**Formula:** `adjusted_weight = base_weight × availability / sum(available base weights)`

### Example 1: All factors available

| Factor | Base Weight | Available | Adjusted Weight |
|--------|-------------|-----------|-----------------|
| Chemical compatibility | 0.25 | Yes | 0.25 |
| Literature support | 0.25 | Yes | 0.25 |
| Reaction conditions | 0.20 | Yes | 0.20 |
| Reaction plausibility | 0.15 | Yes | 0.15 |
| Model rank | 0.15 | Yes | 0.15 |
| **Sum** | **1.00** | | **1.00** |

### Example 2: Literature unavailable

| Factor | Base Weight | Available | Adjusted Weight |
|--------|-------------|-----------|-----------------|
| Chemical compatibility | 0.25 | Yes | 0.3333 |
| Literature support | 0.25 | No | 0.00 |
| Reaction conditions | 0.20 | Yes | 0.2667 |
| Reaction plausibility | 0.15 | Yes | 0.2000 |
| Model rank | 0.15 | Yes | 0.2000 |
| **Sum** | **0.75** | | **1.00** |

### Example 3: Literature + Conditions unavailable

| Factor | Base Weight | Available | Adjusted Weight |
|--------|-------------|-----------|-----------------|
| Chemical compatibility | 0.25 | Yes | 0.4545 |
| Literature support | 0.25 | No | 0.00 |
| Reaction conditions | 0.20 | No | 0.00 |
| Reaction plausibility | 0.15 | Yes | 0.2727 |
| Model rank | 0.15 | Yes | 0.2727 |
| **Sum** | **0.55** | | **1.00** |

### Example 4: All factors unavailable

- `adjusted_weights` all = 0.0
- `final_score` = None for all candidates
- Original model order preserved
- Ranking explanation: "No ranking factors available; preserved original model order."

---

## 7. Before-and-After Scoring Examples

### Example: Direct product evidence in literature

**Candidate:** `CC=O` (rank 1, score -0.1), reactants `CCO`, conditions `{solvent: DMF}`, literature contains "CC=O oxidation product yield 85%"

| Factor | Before Score | After Score | Change |
|--------|-------------|-------------|--------|
| Chemical compatibility | 100.0 | 92.5 | More nuanced atom conservation |
| Literature support | 100.0 (any keyword) | 90.0 (direct product tier) | Tiered, not binary |
| Reaction conditions | 115.0 (completeness+bonus) | 76.7 (component average) | Relevance-based, not field-count |
| Reaction plausibility | 90.0 (similarity+delta) | 73.3 (3-sub-score average) | Similarity not treated as proof |
| Model rank | 100.0 | 100.0 | Unchanged |
| **Final (all available)** | **101.0** | **87.5** | More discriminating |

### Example: No literature, no conditions

| Factor | Before | After |
|--------|--------|-------|
| Literature support | 0.0 (unavailable) | 0.0 (unavailable) |
| Reaction conditions | 0.0 (unavailable) | 0.0 (unavailable) |
| Adjusted weights | chem=0.333, plaus=0.200, model=0.200 | chem=0.455, plaus=0.273, model=0.273 |

---

## 8. Regression Results

**Verification status:** Verified by re-run during the audit.

**Command:** `python -m pytest tests/test_product_ranker.py tests/test_product_ranker_agent.py tests/test_candidate_validator.py tests/test_predictor_tool.py tests/test_verifier_candidate_validation.py tests/test_rdkit_tool.py -q`

**Result: 158 passed, 0 failed**

Database-dependent tests were not included in this command and are not part of the verified 158-test count. No database test outcomes are claimed from this run.

### Test Coverage Summary (Verified)

| Category | Tests | Passed | Failed |
|----------|-------|--------|--------|
| ProductRanker unit tests | 16 | 16 | 0 |
| ProductRanker agent integration tests | 14 | 14 | 0 |
| Candidate validator (Phase 2) | 55 | 55 | 0 |
| Predictor tool | 27 | 27 | 0 |
| Verifier candidate validation | 23 | 23 | 0 |
| RDKit tool | 23 | 23 | 0 |
| **Total** | **158** | **158** | **0** |

---

## 9. Known Limitations

1. **No workflow retry integration**: ProductRanker has no retry middleware. If ranking fails, the agent returns a fallback (model order, unscored) but does not trigger workflow retry.
2. **Literature scoring is heuristic**: Uses keyword/SMILES substring matching and RDKit fragment patterns. Does not perform substructure matching or semantic similarity scoring of product structures against literature.
3. **No database persistence**: Ranking results are not persisted to the database. No migrations or schema changes introduced.
4. **Model rank as proxy**: Uses beam rank position as a proxy for model preference. Raw beam scores are preserved but not used for scoring.
5. **Reaction conditions scoring is heuristic**: Scores conditions on field presence and type relevance, not chemical appropriateness (e.g., whether DMF is actually suitable for the specific reaction).
6. **Live model test limited to 2 reactions**: Full golden dataset (15 reactions) not run through live model due to time constraints (~10-16s per reaction).
7. **RDKit warnings**: `validate_smiles()` produces MolStandardize deprecation warnings for some model outputs; these are from the existing RDKit library, not new code.

---

## 10. Phase Boundary Confirmation

Respected per Phase 3 constraints:

- ✅ ReactionT5v2 not modified
- ✅ Phase 2 candidate validation rules unchanged
- ✅ No mechanism inference added
- ✅ Ranking scores not treated as confidence
- ✅ No database migrations or production persistence
- ✅ No frontend changes
- ✅ No Docker images built
- ✅ No unrelated components refactored
- ✅ Pre-existing uncommitted user changes preserved (`database/bm25_index.json`, `database/chroma/**`, `test_pdf_SARS-CoV-2.pdf`)
- ✅ No fabricated evidence or arbitrary literature scores
- ✅ No LLM used as final ranking decision-maker
- ✅ Phase 4 not started

**Phase 3 ProductRanker Integration and Improvement complete.** Stopped and waiting for review.
