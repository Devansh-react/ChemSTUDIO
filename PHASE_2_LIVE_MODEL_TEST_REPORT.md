# Phase 2 Live Model Test Report — ReactionT5v2 Integration

**Date:** 2026-12-22  
**Scope:** Small live integration test (5 representative reactions) — not the full golden dataset.  
**Status:** Complete — awaiting review and approval.

---

## 1. Pre-flight Checks

All checks performed against the locally running ReactionT5v2 service using the existing Phase 2 `ReactionT5v2Adapter` / `ReactionPredictor` path. No new model integration was created.

| Check | Target | Result |
|-------|--------|--------|
| `GET /health` | `http://127.0.0.1:8000/health` | HTTP 200 — `{"status":"ok","device":"cpu","models":{"forward":true,"retrosynthesis":false,"yield":false}}` |
| `GET /v1/models` | `http://127.0.0.1:8000/v1/models` | HTTP 200 — `reactiont5v2-forward` present, `loaded: true` |
| Forward model available | `/v1/models` | Confirmed (`reactiont5v2-forward`, loaded) |
| Discovery endpoints | `/`, `/models`, `/v1/models`, `/health` | All healthy (`probe_service_endpoints`) |
| ChemStudio configured for port 8000 | `REACTION_T5V2_ENDPOINT` env | Set to `http://127.0.0.1:8000` for this test (existing setting `reaction_t5v2_endpoint` defaults to `""`; the env var is the explicit, required configuration) |
| Model reachable | — | Yes. No connection issue; test proceeded. |

**Model identified:** `sagawa/ReactionT5v2-forward` (reported as `reactiont5v2-forward` in `/v1/models`).

---

## 2. Live Test Execution

**Method:** 5 representative reactions from `tests/golden_dataset/reactions.json` (RXN_001–RXN_005). For each reaction:

1. Reactants (joined canonical SMILES) and reagents sent to `POST /predict/forward` via the existing adapter.
2. `num_beams=5`, `num_return_sequences=5` (up to 5 candidates).
3. Raw model response captured through `ReactionPredictor.predict()` → `_postprocess_t5v2()` → `validate_candidates()`.
4. Candidates canonicalized with RDKit; duplicate canonical products detected.
5. Invalid candidates confirmed visible in audit metadata.
6. Invalid candidates confirmed not selectable.
7. Selected candidate confirmed consistent with verifier expectations (valid, non-rejected, non-duplicate, canonical SMILES matches candidate row and prediction).

No mocked responses were used; all inference is live against `http://127.0.0.1:8000`.

---

## 3. Results Summary

| # | Reaction ID | Type | HTTP | Time (ms) | Candidates | Valid | Invalid | Duplicates | Selected Rank | Canonical Match | Exact Match |
|---|-------------|------|------|-----------|------------|-------|---------|------------|---------------|-----------------|-------------|
| 1 | RXN_001 | N7-alkylation (SN2) | 200 | 13,149.6 | 5 | 5 | 0 | 0 | 1 | Yes | No |
| 2 | RXN_002 | N7-alkylation (SN2) | 200 | 11,666.9 | 5 | 5 | 0 | 0 | 1 | Yes | No |
| 3 | RXN_003 | C8 bromination (EAS) | 200 | 10,365.8 | 5 | 2 | 3 | 0 | 2 | No | No |
| 4 | RXN_004 | N1-alkylation (SN2) | 200 | 24,206.0 | 5 | 3 | 2 | 0 | 1 | Yes | No |
| 5 | RXN_005 | N1-alkylation (SN2) | 200 | 33,216.2 | 5 | 4 | 0 | 1 | 1 | Yes | No |

- **All 5 requests returned HTTP 200.** No connection errors, timeouts, or malabeled responses.
- **Canonical match** compares the selected candidate's RDKit canonical SMILES to the golden `canonical_product_smiles`.
- **Exact match** compares the raw selected SMILES string to the golden raw `product_smiles`; all are `No` because the golden reference stores a non-canonical raw string while the model returns canonicalized SMILES — this is expected and not a defect.

### Selected products (live)

| Reaction | Selected SMILES (canonical) | Rank | Raw model score (beam score) |
|----------|-----------------------------|------|------------------------------|
| RXN_001 | `Cn1c(=O)c2c(ncn2CCNC(=O)c2ccccc2)n(C)c1=O` | 1 | -3.41e-09 |
| RXN_002 | `Cn1c(=O)c2c(ncn2CCC(=O)Nc2ccc(S(=O)(=O)Nc3ncccn3)cc2)n(C)c1=O` | 1 | -0.00216 |
| RXN_003 | `Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O` | 2 | -0.04485 |
| RXN_004 | `Cn1cnc2c1c(=O)n(CC(=O)Nc1ccc(S(=O)(=O)Nc3ncccn3)cc1)c(=O)n2C` | 1 | -1.28e-08 |
| RXN_005 | `Cn1cnc2c1c(=O)n(CCC(=O)Nc1ccc(S(=O)(=O)Nc3ncccn3)cc1)c(=O)n2C` | 1 | -6.36e-05 |

> **Note on scores vs. confidence:** `model_score` values are raw ReactionT5v2 beam scores preserved verbatim in audit metadata. They are **not** calibrated probabilities or confidence values, and prediction confidence remains `null` (no confidence scoring introduced, per Phase 2 boundaries).

---

## 4. Validation Cases (Phase 2 Structural Validation)

Cases observed **naturally** in the live responses:

| Case | Reaction | Evidence |
|------|----------|----------|
| Invalid SMILES retained & marked rejected | RXN_003 (ranks 4, 5), RXN_004 (ranks 4, 5) | `chemical_valid: false`, `rejected: true`, reason `"Invalid SMILES syntax."`, `canonical_smiles: null` |
| Radical species rejected | RXN_003 (ranks 1, 5) | `chemical_valid: false`, reason `"1 Radical species found"` |
| First candidate invalid, second candidate valid selected | RXN_003 | Rank 1 invalid (radical); rank 2 valid and selected |
| Duplicate canonical SMILES preserved in audit | RXN_005 | Rank 2 = duplicate group leader (`duplicate_of_ranks: [4]`); rank 4 marked `is_duplicate: true, duplicate_of_rank: 2` |
| Invalid candidates never selected | All reactions | `invalid_not_selectable: true`; selected rank always points to a chemically valid, non-rejected, non-duplicate row |
| Invalid candidates remain visible in audit | All reactions | Invalid rows retained in `metadata.candidates` with `rejected: true` and `rejection_reason` |
| Verifier consistency | All reactions | `verifier_consistent: true` — selected candidate is valid, non-rejected, non-duplicate, canonical SMILES matches row and prediction |

Cases **not produced naturally** by the 5 live reactions — verified separately via the existing `validate_candidates` unit path (these are **unit checks, not live inference results**; real model responses were not manipulated):

| Case | Verification (unit check) |
|------|---------------------------|
| Product identical to reactant retained & rejected | Candidate `CCO` vs reactant `CCO` → retained, `rejected: true`, reason `"no_reaction: product matches reactant CCO"`, `is_reactant_duplicate: true`; rank 2 selected |
| All candidates invalid → controlled failure | Two invalid candidates → `no_valid_candidate: true`, `selected_candidate: None`, all candidates retained and rejected, full audit metadata preserved |

---

## 5. Errors and Failed Cases

- **No live inference errors.** All 5 POST `/predict/forward` calls succeeded with HTTP 200.
- **RXN_003 canonical match = No.** The model's top valid selection (rank 2, a phenyl-substituted purine) does not match the golden C8-brominated product. This is a model-accuracy outcome, not a validation defect: rank 1 was correctly rejected as a radical species, and the validator selected the highest-rank chemically valid candidate.
- **Exact match = No for all reactions.** Expected — golden `product_smiles` are non-canonical raw strings; the model returns canonicalized SMILES. Canonical match is the correct comparison (4 of 5 match canonically).

There were no crashes, no schema changes, no database writes, and no modifications to the model, frontend, or validation rules.

---

## 6. Phase Boundary Confirmation

Respected per Phase 2 constraints:

- No model modification.
- No ProductRanker or dynamic ranking logic introduced.
- No database schema changes.
- No frontend changes.
- No existing candidate validation rules changed.
- Full golden dataset not run (5 reactions only).
- No unrelated files modified.

Raw model scores are kept separate from confidence; validity is reported separately from prediction accuracy.

---

## 7. Files Used (existing, unmodified except the new test script)

- `tools/prediction/reaction_t5v2_adapter.py` — `ReactionT5v2Adapter` (health, `/predict/forward`, response normalization)
- `tools/prediction/Rxn_predict_tool.py` — `ReactionPredictor.predict()` → `_postprocess_t5v2()` → `validate_candidates()`
- `tools/prediction/candidate_validator.py` — `validate_candidate()` / `validate_candidates()`
- `tools/chemistry/RDKit_tool.py` — `validate_smiles()` (parsing/canonicalization/sanitization reuse)
- `tests/golden_dataset/reactions.json` — 5 reference reactions (read-only)
- `scripts/run_live_model_test.py` — new test harness for this live run

---

## 8. Conclusion

The live ReactionT5v2 service at `http://127.0.0.1:8000` is reachable and healthy, the forward model is loaded, and the existing Phase 2 candidate-validation pipeline correctly:

- validates and canonicalizes all 5 candidates per reaction,
- retains invalid/rejected candidates in audit metadata,
- never selects invalid or duplicate candidates,
- selects the lowest-rank chemically valid non-duplicate candidate,
- detects duplicate canonical products,
- and produces verifier-consistent prediction metadata.

Four of five reactions produce a canonically correct product; RXN_003's top valid prediction differs from the golden brominated product (a model-accuracy matter, not a validation defect). The two validation cases not seen naturally (all-invalid controlled failure, reactant-identical rejection) were confirmed via the existing validator unit path.

Stopped after the report. Waiting for approval before any further work.
