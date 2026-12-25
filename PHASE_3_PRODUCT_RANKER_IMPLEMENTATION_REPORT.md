# Phase 3 ProductRanker Implementation Report

**Date:** 2026-12-24  
**Status:** Phase 3 first implementation complete — awaiting review before further Phase 3 integration.  
**Component:** `agents/product_ranker.py`  
**Tests:** `tests/test_product_ranker.py` (16 tests, all passing)

---

## 1. Architecture

The ProductRanker is a standalone, deterministic scoring and ranking module that evaluates chemically valid, non-duplicate product candidates produced by ReactionT5v2 (Phase 2). It sits after candidate validation in the workflow pipeline and before the verifier/explainer stages.

### Design Principles

- **Independent**: No modifications to ReactionT5v2, Phase 2 candidate validation, database schema, or frontend.
- **Deterministic**: Same input always produces identical ranking output.
- **No LLM decision-making**: No LLM is used as the final ranking decision-maker. All scoring is rule-based.
- **Evidence-based literature**: Literature support is derived exclusively from retrieved context already present in workflow state; no references are invented.
- **Separate from cross-encoder reranker**: Literature retrieval for product ranking is distinct from the existing document cross-encoder reranker (`tools/retrieval/reranker.py`), which operates on document chunks, not product candidates.
- **Raw scores preserved**: Original model rank, raw SMILES, and raw model score (beam score) are preserved on every record. Raw model scores are never interpreted as probabilities or confidence.

### Data Flow

```
Phase 2 candidate_metadata (candidates + validation results)
        │
        ▼
ProductRanker.rank_candidates(state)
        │
        ├─ Filter: exclude invalid candidates (never enter ranking)
        ├─ Filter: exclude duplicate candidates (no separate rank position)
        ├─ Score: 5 deterministic factors (0-100 each)
        ├─ Weight: dynamic redistribution when factors unavailable
        ├─ Rank: sort by final_score descending
        └─ Output: ranked candidates with full audit trace
```

### Files Created

| File | Purpose |
|------|---------|
| `agents/product_ranker.py` | ProductRanker implementation: `rank_candidates(state)` |
| `tests/test_product_ranker.py` | 16 tests covering all required scenarios |

---

## 2. Scoring Formula

### Five Factors

| Factor | Base Weight | Description |
|--------|-------------|-------------|
| Chemical compatibility | 25% | Structural compatibility between reactants and product (atom conservation, carbon allowance, structural difference) |
| Literature support | 25% | Relevance of retrieved literature evidence to the candidate product |
| Reaction conditions | 20% | Completeness and appropriateness of provided reaction conditions |
| Reaction plausibility | 15% | Structural feasibility of the transformation (heavy-atom change, similarity to reactants) |
| Model rank | 15% | Original ReactionT5v2 beam rank (lower rank = higher score) |

### Factor Score Normalization

All factor scores are normalized to the 0–100 range.

### Dynamic Weight Redistribution

When a factor's evidence is unavailable, its weight is redistributed proportionally across available factors:

```
adjusted_weight = base_weight × availability / sum(all available base weights)
```

Where `availability` is 1.0 (available) or 0.0 (unavailable).

**Example**: If literature support (0.25) and reaction conditions (0.20) are unavailable, the remaining weight (0.55) is redistributed:
- chemical_compatibility: 0.25 / 0.55 = 0.4545
- reaction_plausibility: 0.15 / 0.55 = 0.2727
- model_rank: 0.15 / 0.55 = 0.2727

### Final Score

```
final_score = sum(adjusted_weight × factor_score)
```

If **all factors are unavailable**, no score is fabricated. Candidates preserve their original model order and are marked unscored (`final_score: None`).

---

## 3. Candidate Eligibility

### Mandatory Rules

1. **Invalid candidates never enter ranking**: Candidates that failed Phase 2 structural validation (`chemical_valid: False` or `rejected: True`) are excluded from ranking and recorded in `excluded_candidates`.
2. **Duplicate candidates receive no separate ranking position**: Candidates with the same canonical SMILES as a lower-rank candidate are excluded from ranking and recorded in `excluded_candidates` with `is_duplicate: True`.
3. **Original data preserved**: Every ranked candidate record retains `model_rank`, `smiles` (raw), `model_score` (raw beam score), and `canonical_smiles`.
4. **Raw model scores are not confidence**: `model_score` values are beam scores preserved for audit only.

---

## 4. Factor Scoring Details

### Chemical Compatibility (25%)

Uses the existing `validate_reaction_product()` from `tools/chemistry/RDKit_tool.py` (Phase 2-compatible reaction guard) to evaluate:
- Carbon conservation: product carbon atoms within substrate carbon + mechanism allowance
- Non-carbon atom conservation vs resolvable inputs
- Structural difference: product must not match any reactant fragment

### Literature Support (25%)

Searches `retrieved_context` from workflow state (populated by the Retriever agent) for:
- Direct product SMILES mention in chunk content
- Reactant fragment mentions (transformation context)
- Generic reaction-evidence keywords (product, yield, reaction, synthesis, catalysis)

No references are invented. Evidence references include source document, page, section, and retrieval diagnostics.

### Reaction Conditions (20%)

Evaluates completeness of provided conditions against recognized fields (solvent, catalyst, reagent, temperature, base, etc.). Unavailable when no conditions are provided.

### Reaction Plausibility (15%)

Evaluates structural feasibility:
- Products too similar to reactants (Tanimoto > 0.95) score low (no reaction)
- Heavy-atom change indicates a real transformation
- Always available when structures parse

### Model Rank (15%)

Inverse-rank score: rank 1 of N = 100, rank N of N ≈ 0. Always available when model metadata exists.

---

## 5. Auditability

Every ranked candidate record includes:

| Field | Description |
|-------|-------------|
| `model_rank` | Original model beam rank |
| `smiles` | Original raw SMILES |
| `model_score` | Raw model score (beam score, not confidence) |
| `canonical_smiles` | RDKit canonical isomeric SMILES |
| `factor_scores` | Individual factor scores (0-100 or None) |
| `evidence_availability` | Per-factor availability flags |
| `adjusted_weights` | Redistributed weights (sum to 1.0) |
| `final_score` | Weighted final score (0-100 or None) |
| `evidence_references` | Literature evidence sources with citations |
| `ranking_explanation` | Human-readable explanation |
| `ranking_method` | Method identifier (`deterministic_factor_scoring_v1`) |
| `ranking_version` | Version string (`1.0.0`) |
| `rank_position` | Final rank position (1-based) |
| `chemical_valid` / `rejected` / `is_duplicate` | Eligibility flags |
| `validation_results` | Phase 2 validation details |

Every score is traceable to its factor, weight, and evidence source.

---

## 6. Test Results

**Command:** `python -m pytest tests/test_product_ranker.py -v`

**Result: 16 passed, 0 failed**

| Test | Coverage |
|------|----------|
| `test_score_calculation_all_factors_available` | Correct score calculation with all factors |
| `test_weight_redistribution_missing_literature` | Dynamic weight redistribution (literature unavailable) |
| `test_weight_redistribution_missing_conditions` | Dynamic weight redistribution (conditions unavailable) |
| `test_weight_redistribution_multiple_unavailable` | Multiple factors unavailable |
| `test_all_factors_unavailable_preserves_model_order` | All factors unavailable → model order, unscored |
| `test_invalid_candidates_excluded` | Invalid candidates never ranked |
| `test_invalid_candidate_never_ranked_above_valid` | Invalid candidate excluded even with best rank |
| `test_duplicate_candidates_no_separate_position` | Duplicate exclusion |
| `test_ranking_order_by_final_score` | Ranking sorted by final score descending |
| `test_deterministic_repeated_results` | Identical input → identical output |
| `test_fallback_to_model_order_when_unscored` | Fallback to model order when unscored |
| `test_empty_candidate_list` | Empty input handled gracefully |
| `test_missing_metadata` | Missing metadata handled gracefully |
| `test_malformed_candidate_excluded` | Non-dict candidates excluded |
| `test_audit_fields_present` | Complete audit trace on every record |
| `test_preserves_raw_model_score_not_confidence` | Raw scores preserved, not treated as confidence |

### Regression Tests

The broader non-database test suite (241 tests including candidate validator, predictor tool, RDKit tool, T5v2 adapter, evaluation, pipeline QA) passes with no regressions.

Database-dependent tests (113 errors, 2 failures) are pre-existing infrastructure issues: PostgreSQL is not running in this environment. These are unrelated to the ProductRanker implementation.

---

## 7. Example Ranking Output

### All Factors Available

```json
{
  "candidates": [
    {
      "model_rank": 1,
      "smiles": "CC=O",
      "model_score": -0.1,
      "canonical_smiles": "CC=O",
      "factor_scores": {
        "chemical_compatibility": 100.0,
        "literature_support": 100.0,
        "reaction_conditions": 90.0,
        "reaction_plausibility": 90.0,
        "model_rank": 100.0
      },
      "evidence_availability": {
        "chemical_compatibility": true,
        "literature_support": true,
        "reaction_conditions": true,
        "reaction_plausibility": true,
        "model_rank": true
      },
      "adjusted_weights": {
        "chemical_compatibility": 0.25,
        "literature_support": 0.25,
        "reaction_conditions": 0.20,
        "reaction_plausibility": 0.15,
        "model_rank": 0.15
      },
      "final_score": 97.0,
      "evidence_references": [
        {
          "source": "study.pdf",
          "page": 2,
          "snippet": "CC=O oxidation product reported..."
        }
      ],
      "ranking_explanation": "Deterministic factor scoring (v1.0.0). Factors: chemical_compatibility=on, literature_support=on, reaction_conditions=on, reaction_plausibility=on, model_rank=on.",
      "ranking_method": "deterministic_factor_scoring_v1",
      "ranking_version": "1.0.0",
      "rank_position": 1,
      "chemical_valid": true,
      "rejected": false,
      "is_duplicate": false
    }
  ],
  "excluded_candidates": [],
  "all_factors_unavailable": false,
  "ranking_method": "deterministic_factor_scoring_v1",
  "ranking_version": "1.0.0",
  "base_weights": { "chemical_compatibility": 0.25, ... },
  "adjusted_weights": { ... },
  "factor_availability": { ... },
  "total_eligible": 1,
  "total_excluded": 0
}
```

### All Factors Unavailable (Fallback)

```json
{
  "candidates": [
    {
      "model_rank": 1,
      "smiles": "CC=O",
      "model_score": -0.1,
      "canonical_smiles": "CC=O",
      "final_score": null,
      "ranking_explanation": "No ranking factors available; preserved original model order.",
      "rank_position": 1,
      ...
    }
  ],
  "all_factors_unavailable": true,
  ...
}
```

---

## 8. Limitations

1. **No workflow integration yet**: The ProductRanker is a standalone module (`agents/product_ranker.py`). It is not yet wired into the LangGraph supervisor workflow (`agents/supervisor.py`) or the agent registry (`utils/agent_registry.py`). Integration is deferred to a later Phase 3 step pending review.
2. **Literature support is heuristic**: Literature matching uses keyword/SMILES substring overlap on retrieved context. It does not perform substructure matching or semantic similarity scoring of product structures against literature.
3. **No database persistence**: Ranking results are not persisted to the database. No migrations or schema changes are introduced.
4. **Model rank as proxy**: Model rank scoring uses beam rank position as a proxy for model preference. Raw beam scores are preserved but not used for scoring (not interpreted as probabilities).
5. **Reaction conditions scoring is completeness-based**: Scores conditions on field presence, not chemical appropriateness (e.g., whether DMF is actually suitable for the reaction). This is a deterministic heuristic, not a chemical expert system.

---

## 9. Phase Boundary Confirmation

Respected per Phase 3 constraints:

- ✅ ReactionT5v2 not modified
- ✅ Phase 2 candidate validation unchanged
- ✅ No mechanism inference added
- ✅ Ranking scores not treated as confidence
- ✅ No database migrations or production persistence
- ✅ No frontend changes
- ✅ No Docker images built
- ✅ No unrelated files refactored
- ✅ No fabricated evidence or arbitrary literature scores
- ✅ No LLM used as final ranking decision-maker

**Stopped after first ProductRanker implementation.** Waiting for review before proceeding to workflow integration or further Phase 3 work.
