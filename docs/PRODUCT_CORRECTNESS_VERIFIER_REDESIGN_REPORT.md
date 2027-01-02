# ChemSTUDIO Product Correctness Verifier Redesign

## Status

Implemented in the current working tree. The redesign adds an evidence-based
correctness result without changing candidate ranking or the legacy structural
verification fields.

## Architecture

The existing flow remains:

`validator → retriever → pre-review → ReactionT5v2 → product ranker → verifier → confidence → explainer`

The verifier still consumes the selected ranked candidate and the existing
RDKit/candidate-validation output. The new logical flow inside verification is:

`structural result → trusted reference evidence → RDKit comparison → correctness classifier`

Existing RAG chunks remain the source of provenance. A retrieved chunk is not
treated as a product reference unless an upstream curated/golden-data resolver
marks it with `trusted_reference`, `reaction_specific`, and `product_explicit`
metadata. This prevents generic literature similarity from becoming a false
correctness claim.

## Implementation

Added:

- `tools/verification/product_correctness.py`: deterministic three-label
  classifier, evidence trust checks, provenance serialization, and RDKit
  canonical-isomeric comparison.
- `tools/verification/reference_extraction.py`: conservative extraction from
  structured RAG metadata or explicitly labelled product-SMILES passages,
  RDKit validation, normalization, and provenance preservation.
- `tools/verification/evidence_judge.py`: separate JSON-validating LLM evidence
  judge. It assesses reaction relevance and explicit product support but cannot
  assign the final chemical label.
- `tools/verification/reference_pipeline.py`: combines curated references with
  judged RAG candidates and promotes only sufficient same-reaction evidence.
- `tests/test_product_correctness.py`: structural, reference, evidence,
  classification, stereo/salt, conflict, and RXN_003 regression coverage.
- `tests/test_reference_evidence_pipeline.py`: extraction, provenance,
  malformed/failed judge, conflict, and pipeline-promotion coverage.

Modified:

- `agents/verifier.py`: emits `correctness_result` and keeps structural
  validation separate from correctness.
- `graph/state.py` / `utils/schema.py`: carry reference evidence and the
  correctness result through the workflow.
- `api/routes.py` / `schemas/response.py`: expose correctness in prediction
  responses, stored prediction summaries, and verification metadata.
- `agents/supervisor.py`: persists the result using existing JSONB metadata.
- `middleware/retry.py` / `middleware/post_review.py`: trusted mismatches use
  the existing bounded retry/review path; missing evidence never causes retry.
- `agents/verifier.py`: runs the reference extraction/judge pipeline only when
  an explicit product candidate exists in retrieved evidence, then persists
  extraction and judge diagnostics in existing JSONB metadata.

No new database table or duplicate RAG pipeline was introduced.

## Output contract

The classifier emits:

`correctness_label`, `correctness_reason`, `structural_validation_status`,
`reference_available`, `reference_match`, `reference_product`,
`evidence_sources`, `evidence_confidence`, and `uncertainty_reason`.

`verification_status=verified` remains a legacy structural/provenance status;
it is not chemical truth. `correctness_label` is authoritative for product
correctness. API `success` is false for an explicit trusted-reference
`INCORRECT`, but remains compatible for structurally valid `UNCERTAIN` results.

## RXN_003

The existing golden fixture was used directly. The historically predicted
product is valid under RDKit, but differs from the trusted brominated product.
The new result is:

- structural validation: `PASS`
- reference match: `MISMATCH`
- correctness: `INCORRECT`

It cannot become `CORRECT` from SMILES validity alone.

## Testing

Fresh deterministic results in this run:

- `tests/test_product_correctness.py`: **9 passed**
- `tests/test_reference_evidence_pipeline.py`: **9 passed**
- correctness + verifier + optional-advisory + product-ranker subset:
  **57 passed**
- compile check for changed Python modules: **passed**
- bounded mismatch retry/review probe: **passed**

The earlier complete live audit remains available in `live_audit_run/` and
recorded **51 passed, 0 failed** scenarios before this redesign. It verified
the real HTTP workflow, persistence, RAG traceability, idempotency, and model
service. That audit reproduced RXN_003 as structurally verified but chemically
wrong; the new deterministic regression now rejects it.

The fresh API/E2E batch did not complete: the test process stalled without a
summary and was stopped. The current live model endpoint was reachable, and
PostgreSQL/Redis were restarted successfully, but the backend port became
unreachable from the separate probe after startup. Therefore no new live
prediction result is claimed for this redesign.

## Known limitations

1. The extractor is intentionally conservative: generic prose, reaction
   similarity, and unlabelled product mentions are not promoted to trusted
   evidence. A structured extractor or curated resolver may still be needed
   for papers whose products are shown only as drawings.
2. Ordinary live predictions without trusted reference evidence correctly
   return `UNCERTAIN`; they are not upgraded to `CORRECT` by rank, validity,
   mechanism inference, or an LLM explanation.
3. Mechanism inference remains available as a compatibility/advisory workflow
   stage, but it is not used by the new correctness classifier or as proof of
   product correctness. The retired direct mechanism verifier and its score
   gate are removed.
4. The full post-change live API regression still needs one clean run after
   the backend process/port issue is resolved.

## Explicit answers

1. The retired direct mechanism-based product verifier is removed from active
   product verification. The separate inference advisory remains for existing
   consumers and does not gate correctness.
2. Structural validation is reused from the existing candidate/verifier path;
   no duplicate validator was added.
3. Yes. Structural status and correctness are separate fields.
4. Yes. A trusted, reaction-specific reference can produce `CORRECT` or
   `INCORRECT` after RDKit comparison.
5. Yes. Missing, ambiguous, or conflicting evidence produces `UNCERTAIN`.
6. Yes. RXN_003 now produces `INCORRECT` in the regression test.
7. Trusted mismatches use bounded regeneration and then review; absent
   evidence does not retry automatically.
8. The focused redesign/regression tests pass; the full API/E2E batch is
   blocked by the environment stall described above.
9. The prior real HTTP workflow was tested completely; a new post-change live
   prediction run is still pending the backend port issue.
10. The classifier integration is ready for the next integration stage, with
    trusted reference extraction/resolution and one clean live rerun remaining.
