# Phase 1 Database Design: Additive `PredictionCandidate` Storage

**Status:** Design document only. No database tables, ORM models, SQL schema files, or migrations were modified or executed in Phase 1.

**Scope:** This document defines an additive future table for multi-candidate ReactionT5v2 predictions while preserving the existing single-product contract (`predictions.prediction`) and all current database behavior.

**Relationship to Phase 1 code:** The Phase 1 `ReactionT5v2Adapter` returns normalized candidates in memory:

```json
{
  "success": true,
  "model": "ReactionT5v2-base",
  "task": "forward",
  "candidates": [
    {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
    {"model_rank": 2, "smiles": "C=C", "model_score": -1.50}
  ],
  "metadata": {"candidate_count": 2}
}
```

None of these candidates are persisted in Phase 1. Candidate validation, selection, ranking, persistence APIs, and migrations are intentionally deferred to Phase 2 and Phase 3.

---

## 1. Design principles

1. **Additive only.** Add one new table, `prediction_candidates`. Do not alter existing columns, constraints, indexes, or data in `predictions`, `workflow_runs`, `human_reviews`, or any other existing table.
2. **Preserve the single-product contract.** `predictions.prediction` remains `TEXT NOT NULL` and remains the authoritative selected product for existing API responses, verification, explanation, display, and legacy clients.
3. **Keep model rank and raw score separate from ranking.** `model_rank` and `model_score` are the generator's outputs. Ranking fields (`ranking_score`, `ranking_breakdown`, `ranking_reasons`) stay nullable and unpopulated until Phase 3.
4. **Do not interpret model score as a probability.** `model_score` stores the raw ReactionT5v2 `score` (for example a negative log-probability-like value). It is not copied into `predictions.confidence` and has no `[0, 1]` check constraint.
5. **No duplicate workflow metadata.** Candidate rows reference their owning `prediction_id`; workflow/user/input/conditions/mechanism metadata remains on `predictions` and `workflow_runs` and is reached by join.
6. **One candidate row per model rank per prediction.** Enforced by `UNIQUE (prediction_id, model_rank)`.
7. **Deterministic duplicate canonical SMILES policy.** Described in Section 5 and enforced by a partial unique index.

---

## 2. Entity-relationship diagram

### ER diagram

```mermaid
erDiagram
    USERS ||--o{ WORKFLOW_RUNS : "owns"
    WORKFLOW_RUNS ||--o{ PREDICTIONS : "has prediction attempts"
    PREDICTIONS ||--o{ PREDICTION_CANDIDATES : "owns model candidates"
    PREDICTIONS ||--o{ HUMAN_REVIEWS : "optionally reviewed prediction"

    PREDICTIONS {
        uuid id PK
        uuid workflow_run_id FK
        int attempt_no
        text prediction "selected product; legacy-compatible"
        float confidence "legacy calibrated-style field; untouched"
        jsonb prediction_metadata
        jsonb validation_results
        timestamp created_at
    }

    PREDICTION_CANDIDATES {
        uuid id PK
        uuid prediction_id FK
        int model_rank
        text product_smiles
        text canonical_smiles "nullable until validation"
        float model_score "raw score; not a probability"
        bool chemical_valid
        jsonb validation_results
        float ranking_score "nullable until Phase 3"
        jsonb ranking_breakdown "nullable until Phase 3"
        jsonb ranking_reasons "nullable until Phase 3"
        bool is_selected
        jsonb metadata
        timestamp created_at
    }
```

---

## 3. Proposed table definition: `PredictionCandidate` / `prediction_candidates`

| Column | SQL type | Nullable | Default | Description |
| --- | --- | --- | --- | --- |
| `id` | `UUID` | No | Application `uuid4()` | Primary key. Matches existing UUID primary-key style (`predictions.id`). |
| `prediction_id` | `UUID` | No | — | Foreign key to `predictions.id` with `ON DELETE CASCADE`. Links the candidate to one prediction attempt. |
| `model_rank` | `INTEGER` | No | — | Raw generator rank from ReactionT5v2 (`1`-based), preserved as `model_rank`. `CHECK (model_rank >= 1)`. |
| `product_smiles` | `TEXT` | No | — | Raw product SMILES returned by the model. For the selected candidate this matches `predictions.prediction`. Non-empty `CHECK`. |
| `canonical_smiles` | `TEXT` | Yes | `NULL` | RDKit canonical SMILES populated during Phase 2 chemistry validation. `NULL` when validation cannot parse/canonicalize the candidate. |
| `model_score` | `DOUBLE PRECISION` | No | — | Raw ReactionT5v2 `score`, preserved without normalization. May be negative. **Never interpreted as a probability.** No range constraint. |
| `chemical_valid` | `BOOLEAN` | No | `FALSE` | Per-candidate chemistry validation flag populated in Phase 2. Phase 1 has no candidate-level validation. |
| `validation_results` | `JSONB` | No | `'{}'::jsonb` | Per-candidate validation detail (RDKit parse result, guard outcomes, reasons). Does not duplicate workflow-level validation results. |
| `ranking_score` | `DOUBLE PRECISION` | Yes | `NULL` | Reserved for Phase 3 ranking. Must remain `NULL` until Phase 3. Not a probability and carries no range check. |
| `ranking_breakdown` | `JSONB` | Yes | `NULL` | Reserved for Phase 3 component contributions/weights. `NULL` until Phase 3. |
| `ranking_reasons` | `JSONB` | Yes | `NULL` | Reserved for Phase 3 human-readable selection/ranking reasons (typically a JSON array). `NULL` until Phase 3. |
| `is_selected` | `BOOLEAN` | No | `FALSE` | Marks the candidate synchronized with `predictions.prediction`. At most one selected candidate per prediction (partial unique index). |
| `metadata` | `JSONB` | No | `'{}'::jsonb` | Candidate-specific extras only (for example merged duplicate raw values, tokenizer extras, model-service task metadata). Must not duplicate workflow-level metadata. |
| `created_at` | `TIMESTAMP WITHOUT TIME ZONE` | No | `now() AT TIME ZONE 'utc'` (or application `datetime.utcnow()`) | Creation timestamp, matching the existing naive-UTC timestamp convention. |

### Future SQLAlchemy model mapping note (documentation only — not added in Phase 1)

`Base.metadata` is a reserved SQLAlchemy declarative attribute, so the future ORM model should map an attribute such as `candidate_metadata` to the database column name `"metadata"`, mirroring `Document.document_metadata` in `database/models.py`:

```python
# Phase 2 only — not present in Phase 1.
class PredictionCandidate(Base):
    __tablename__ = "prediction_candidates"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Foreign key is defined exactly once, through the named
    # ForeignKeyConstraint in __table_args__ below (not inline ForeignKey).
    prediction_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    model_rank: Mapped[int] = mapped_column(nullable=False)
    product_smiles: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_smiles: Mapped[Optional[str]] = mapped_column(Text)
    model_score: Mapped[float] = mapped_column(nullable=False)
    chemical_valid: Mapped[bool] = mapped_column(nullable=False, default=False)
    validation_results: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    ranking_score: Mapped[Optional[float]]
    ranking_breakdown: Mapped[Optional[dict]] = mapped_column(JSONB)
    ranking_reasons: Mapped[Optional[list]] = mapped_column(JSONB)
    is_selected: Mapped[bool] = mapped_column(nullable=False, default=False)
    candidate_metadata: Mapped[dict] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=datetime.utcnow)

    prediction: Mapped["Prediction"] = relationship(back_populates="candidates")

    __table_args__ = (
        ForeignKeyConstraint(
            ["prediction_id"],
            ["predictions.id"],
            ondelete="CASCADE",
            name="fk_prediction_candidates_prediction",
        ),
        UniqueConstraint(
            "prediction_id",
            "model_rank",
            name="uq_prediction_candidates_prediction_rank",
        ),
        CheckConstraint(
            "model_rank >= 1",
            name="ck_prediction_candidates_model_rank_positive",
        ),
        CheckConstraint(
            "length(btrim(product_smiles)) > 0",
            name="ck_prediction_candidates_product_smiles_nonempty",
        ),
        Index("idx_prediction_candidates_prediction", "prediction_id"),
        Index(
            "idx_prediction_candidates_selected",
            "prediction_id",
            unique=True,
            postgresql_where=text("is_selected IS TRUE"),
        ),
        Index(
            "uq_prediction_candidates_canonical",
            "prediction_id",
            "canonical_smiles",
            unique=True,
            postgresql_where=text("canonical_smiles IS NOT NULL"),
        ),
    )
```

The existing `Prediction` model would add only an ORM relationship in Phase 2:

```python
# Phase 2 only — no column changes to predictions.
candidates: Mapped[list["PredictionCandidate"]] = relationship(
    back_populates="prediction",
    cascade="all, delete-orphan",
)
```

---

## 4. Relationships and cascade behavior

- **`PredictionCandidate.prediction_id` -> `predictions.id`** (`ON DELETE CASCADE`): each candidate belongs to exactly one prediction attempt. Deleting a prediction deletes its candidates.
- **`Prediction.workflow_run_id` -> `workflow_runs.id`** (`ON DELETE CASCADE`, existing): deleting a workflow run deletes its predictions, which cascades to their candidates through PostgreSQL foreign-key cascades.
- **`HumanReview.prediction_id` -> `predictions.id`** (`ON DELETE SET NULL`, existing): unchanged. Candidate selection does not change how reviews reference the parent prediction.
- **No candidate-to-user or candidate-to-workflow-run foreign key.** Ownership and authorization derive through `prediction_candidates.prediction_id -> predictions.workflow_run_id -> workflow_runs.user_id`. This is the normal pattern already used by workflow steps and predictions.
- **No duplicate workflow metadata.** Candidate rows do not store `workflow_run_id`, `user_id`, input reactants, conditions, mechanism, explanation, warnings, or workflow-level validation/confidence fields. Those remain on `predictions`, `workflow_runs`, and `workflow_steps`.

---

## 5. Keys, indexes, and duplicate canonical SMILES policy

### Uniqueness and indexes

1. **Uniqueness for `(prediction_id, model_rank)`**
   - Constraint: `uq_prediction_candidates_prediction_rank UNIQUE (prediction_id, model_rank)`.
   - Rationale: the generator rank is unique within one prediction attempt. Re-ingesting the same candidate set with the same ranks conflicts instead of creating ambiguous duplicate rank rows.
2. **Index on prediction ID**
   - `idx_prediction_candidates_prediction` on `prediction_id`.
   - Supports listing/fetching all candidates for a prediction and cascade deletes.
3. **Index on selected candidate**
   - `idx_prediction_candidates_selected` is a partial unique index on `(prediction_id) WHERE is_selected IS TRUE`.
   - Supports fast lookup of the selected candidate and guarantees **at most one** selected row per prediction. Zero selected rows are permitted for legacy predictions or incomplete writes; application transactions keep it synchronized with `predictions.prediction`.
4. **Canonical SMILES lookup/duplicate index**
   - `uq_prediction_candidates_canonical` is a partial unique index on `(prediction_id, canonical_smiles) WHERE canonical_smiles IS NOT NULL`.
   - Supports duplicate detection and enforces the deduplication policy below for valid canonicalized candidates.

### Duplicate canonical SMILES policy

Raw model predictions may contain two different strings that RDKit canonicalizes to the same molecule, or multiple rows with unparseable SMILES. The policy is:

1. **Invalid candidates are kept individually.** During Phase 2 validation, if a candidate cannot be parsed/canonicalized, store `chemical_valid = FALSE`, `canonical_smiles = NULL`, and per-candidate details in `validation_results`. Multiple such rows are allowed for the same prediction because each has a distinct `model_rank`; the partial unique index only covers `canonical_smiles IS NOT NULL`.
2. **Valid duplicates are merged deterministically before insert.** Among valid candidates sharing the same non-null `canonical_smiles` within one prediction, retain the row with the **lowest `model_rank`** as the stored candidate. Preserve the raw input of merged duplicates in the retained row's `metadata` under a `duplicates` array, for example:
   ```json
   {
     "duplicates": [
       {"model_rank": 3, "product_smiles": "O=CC", "model_score": -2.4}
     ]
   }
   ```
   Append all duplicate raw ranks/smiles/scores there; do not fabricate new ranks or scores and do not convert scores to probabilities.
3. **Ranks may have gaps after merging.** For example, if ranks 1 and 3 canonicalize to the same SMILES, rank 1 is stored and rank 3 is recorded in `metadata.duplicates`; rank 2 remains if distinct. `(prediction_id, model_rank)` remains unique.
4. **Application and database enforcement.** Phase 2 persistence code performs the merge before insert and the partial unique index `uq_prediction_candidates_canonical` guards against races or bugs. If a future phase decides to retain raw duplicates as separate rows, it must drop this index in its own migration and define selection tie-breaking; Phase 1 recommends against that because duplicate selectable rows create ambiguous UI/ranking behavior.

---

## 6. Nullable ranking fields until Phase 3

- `ranking_score`, `ranking_breakdown`, and `ranking_reasons` are nullable with **no default value** and remain `NULL` throughout Phase 1 and Phase 2.
- No `NOT NULL`, `BETWEEN 0 AND 1`, or other range constraint is applied to `ranking_score`: ranking scores are not calibrated probabilities and their scale may change with Phase 3 ranking designs.
- Phase 1 does not compute ranking, candidate-level validation, or dynamic weights.
- When Phase 3 introduces ranking, it can populate these columns for new candidate rows without changing the table shape or breaking existing rows; readers must treat `NULL` ranking fields as "not ranked yet" and fall back to `model_rank`/`predictions.prediction`.
- The table purposefully stores no weights, model versions, or ranking configuration columns in Phase 1. If Phase 3 needs versioned weight provenance, keep it in `ranking_breakdown` or add a later additive table/migration; do not encode dynamic weights as columns in Phase 1.

---

## 7. Selected product synchronization with `Prediction.prediction`

- `predictions.prediction` remains the existing authoritative single-product string. It is **not** removed, renamed, or made nullable.
- When Phase 2 persists candidates, the selected candidate has `is_selected = TRUE`, and its `product_smiles` must equal `predictions.prediction`. `canonical_smiles` may additionally hold the RDKit-normalized representation.
- Because existing `predictions` rows have no candidate rows, readers must treat a missing selected candidate as valid legacy data and use `predictions.prediction` as the source of truth.
- Selection changes (for example a Phase 2/3 selection action) update `is_selected` and `predictions.prediction` in the **same transaction** so the two representations cannot diverge. The selecting transaction must lock the parent `predictions` row with `FOR UPDATE` to serialize concurrent selections, verify that the candidate belongs to that prediction and passed chemical validation (`chemical_valid IS TRUE` and a non-null `canonical_smiles`), clear the previous selected row, set the new row to `TRUE`, verify both the candidate update and the `predictions` update affected exactly one row, and roll back on any failure. See the safe selection transaction in Section 9.
- The existing `predictions.confidence` column remains untouched and is not populated from `model_score`; ReactionT5v2 scores are raw model scores, not calibrated probabilities.

---

## 8. Additive DDL proposal (for a future Phase 2 migration — not executed in Phase 1)

Proposed PostgreSQL DDL for a future Alembic revision (for example `0002_add_prediction_candidates`, revising `0001_document_pgvector`):

```sql
CREATE TABLE prediction_candidates (
    id UUID NOT NULL,
    prediction_id UUID NOT NULL,
    model_rank INTEGER NOT NULL,
    product_smiles TEXT NOT NULL,
    canonical_smiles TEXT,
    model_score DOUBLE PRECISION NOT NULL,
    chemical_valid BOOLEAN NOT NULL DEFAULT FALSE,
    validation_results JSONB NOT NULL DEFAULT '{}'::jsonb,
    ranking_score DOUBLE PRECISION,
    ranking_breakdown JSONB,
    ranking_reasons JSONB,
    is_selected BOOLEAN NOT NULL DEFAULT FALSE,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    PRIMARY KEY (id),
    CONSTRAINT fk_prediction_candidates_prediction
        FOREIGN KEY (prediction_id) REFERENCES predictions (id) ON DELETE CASCADE,
    CONSTRAINT uq_prediction_candidates_prediction_rank
        UNIQUE (prediction_id, model_rank),
    CONSTRAINT ck_prediction_candidates_model_rank_positive
        CHECK (model_rank >= 1),
    CONSTRAINT ck_prediction_candidates_product_smiles_nonempty
        CHECK (length(btrim(product_smiles)) > 0)
);

CREATE INDEX idx_prediction_candidates_prediction
    ON prediction_candidates (prediction_id);

CREATE UNIQUE INDEX idx_prediction_candidates_selected
    ON prediction_candidates (prediction_id)
    WHERE is_selected IS TRUE;

CREATE UNIQUE INDEX uq_prediction_candidates_canonical
    ON prediction_candidates (prediction_id, canonical_smiles)
    WHERE canonical_smiles IS NOT NULL;
```

### Additive migration notes

1. **No changes to existing tables.** Do not add columns to `predictions`, alter its unique constraint `uq_predictions_run_attempt`, change its `prediction TEXT NOT NULL` column, or touch `human_reviews`/`workflow_runs`. The DDL is one `CREATE TABLE` plus indexes/constraints.
2. **Deploy order (future Phase 2):**
   - Apply the schema migration first. Existing application versions ignore the new table, so this is backward compatible.
   - Deploy application code that writes `predictions.prediction` and candidate rows in one transaction (selected `product_smiles` matching `predictions.prediction`).
   - Enable reads of candidates behind an additive response/feature path; keep fallback to `predictions.prediction` when no candidates exist.
3. **Transaction safety.** PostgreSQL supports transactional DDL; run the migration in the normal Alembic transaction. Creating an empty table and indexes does not rewrite existing tables.
4. **Backfill not required.** Existing predictions legitimately have zero candidates and continue to work through `predictions.prediction`. Optional synthetic backfill of one candidate per legacy prediction is not recommended because it would invent `model_score` values; leave legacy rows without candidates.

### Rollback notes

1. **Application rollback first.** Deploy the previous application version, which ignores `prediction_candidates` and reads/writes `predictions.prediction` exactly as before. No existing table was changed, so old code remains compatible.
2. **Schema rollback:**
   ```sql
   DROP INDEX IF EXISTS uq_prediction_candidates_canonical;
   DROP INDEX IF EXISTS idx_prediction_candidates_selected;
   DROP INDEX IF EXISTS idx_prediction_candidates_prediction;
   DROP TABLE IF EXISTS prediction_candidates;
   ```
   Dropping the table removes its constraints and indexes. Because `predictions` is untouched, rollback does not lose the single-product prediction history.
3. **Data caution after Phase 2/3 writes:** Candidate rows may contain data not present in `predictions.prediction` (alternatives, validation details, ranking breakdown). If rollback occurs after production writes, export/back up `prediction_candidates` first. The Alembic downgrade can drop an empty/exported table; it must not alter or delete `predictions` rows.
4. **No destructive rollback in Phase 1.** Phase 1 creates no migration, no table, and no ORM model, so there is nothing to roll back in the current codebase.

---

## 9. Usage examples

### Example rows for a ReactionT5v2 response

For normalized adapter output:

```json
{
  "model": "ReactionT5v2-base",
  "task": "forward",
  "candidates": [
    {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
    {"model_rank": 2, "smiles": "C=C", "model_score": -1.50}
  ],
  "metadata": {"candidate_count": 2}
}
```

The future candidate rows for one `predictions.id` could look like:

| model_rank | product_smiles | canonical_smiles | model_score | chemical_valid | is_selected | ranking_score | ranking_breakdown | ranking_reasons |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `CC=O` | `CC=O` | `-0.12` | `true` | `true` | `NULL` | `NULL` | `NULL` |
| 2 | `C=C` | `C=C` | `-1.50` | `true` | `false` | `NULL` | `NULL` | `NULL` |

And `predictions.prediction` remains `CC=O` (the selected candidate), while `predictions.confidence` remains whatever legacy calibration value it had (for example `NULL` for ReactionT5v2; never `-0.12`).

Insert example:

```sql
INSERT INTO prediction_candidates (
    id, prediction_id, model_rank, product_smiles, canonical_smiles,
    model_score, chemical_valid, validation_results,
    ranking_score, ranking_breakdown, ranking_reasons,
    is_selected, metadata, created_at
) VALUES (
    '11111111-1111-1111-1111-111111111111',
    'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
    1, 'CC=O', 'CC=O', -0.12, TRUE,
    '{"rdkit_valid": true, "guards": {"is_valid": true, "reasons": []}}'::jsonb,
    NULL, NULL, NULL, TRUE, '{}'::jsonb, now() AT TIME ZONE 'utc'
);
```

### Query examples

Selected candidate for a prediction:

```sql
SELECT id, model_rank, product_smiles, canonical_smiles, model_score
FROM prediction_candidates
WHERE prediction_id = :prediction_id
  AND is_selected IS TRUE;
```

All candidates for a prediction ordered by the generator rank:

```sql
SELECT model_rank, product_smiles, canonical_smiles, model_score,
       chemical_valid, validation_results, ranking_score, is_selected
FROM prediction_candidates
WHERE prediction_id = :prediction_id
ORDER BY model_rank ASC;
```

Backward-compatible selected product read (legacy rows with no candidates fall back to `predictions.prediction`):

```sql
SELECT
    p.id AS prediction_id,
    COALESCE(
        (
            SELECT c.product_smiles
            FROM prediction_candidates c
            WHERE c.prediction_id = p.id
              AND c.is_selected IS TRUE
            LIMIT 1
        ),
        p.prediction
    ) AS selected_product,
    p.prediction AS legacy_prediction
FROM predictions p
JOIN workflow_runs r ON r.id = p.workflow_run_id
WHERE p.id = :prediction_id
  AND r.user_id = :user_id;
```

Candidates for the latest attempt of a workflow run, authorized by user ownership:

```sql
SELECT c.model_rank, c.product_smiles, c.model_score, c.chemical_valid,
       c.ranking_score, c.is_selected
FROM prediction_candidates c
JOIN predictions p ON p.id = c.prediction_id
JOIN workflow_runs r ON r.id = p.workflow_run_id
WHERE p.workflow_run_id = :workflow_run_id
  AND r.user_id = :user_id
  AND p.attempt_no = (
      SELECT MAX(p2.attempt_no)
      FROM predictions p2
      WHERE p2.workflow_run_id = p.workflow_run_id
  )
ORDER BY c.model_rank ASC;
```

Phase 3 ranked candidates query (ranking fields still nullable until populated):

```sql
SELECT model_rank, product_smiles, model_score, chemical_valid,
       ranking_score, ranking_breakdown, ranking_reasons, is_selected
FROM prediction_candidates
WHERE prediction_id = :prediction_id
ORDER BY
    (ranking_score IS NULL) ASC,
    ranking_score DESC NULLS LAST,
    model_rank ASC;
```

Duplicate canonical SMILES check within a prediction:

```sql
SELECT canonical_smiles, COUNT(*) AS candidate_count
FROM prediction_candidates
WHERE prediction_id = :prediction_id
  AND canonical_smiles IS NOT NULL
GROUP BY canonical_smiles
HAVING COUNT(*) > 1;
```

### Selection update transaction (atomic, validated, and concurrency-safe)

Selecting a candidate must not trust caller-supplied IDs blindly. The transaction below locks the parent prediction row first, which serializes concurrent selection requests for the same prediction, then validates the candidate, changes `is_selected`, and synchronizes `predictions.prediction` in the same transaction. Any validation failure, row-count mismatch, or exception aborts and rolls back every change.

Use a PostgreSQL function (or an application transaction executing the same statements and checking the same row counts):

```sql
CREATE OR REPLACE FUNCTION select_prediction_candidate(
    p_prediction_id UUID,
    p_candidate_id UUID
)
RETURNS TABLE (
    prediction_id UUID,
    candidate_id UUID,
    selected_product TEXT
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_product_smiles TEXT;
    v_rows_cleared INTEGER;
    v_rows_updated INTEGER;
BEGIN
    -- Lock the parent row for the whole selection transaction. Concurrent
    -- selections for this prediction wait here, then observe the previously
    -- committed selection before changing it.
    PERFORM 1
    FROM predictions AS p
    WHERE p.id = p_prediction_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'prediction % not found', p_prediction_id
            USING ERRCODE = 'P0002';
    END IF;

    -- Verify the candidate belongs to this prediction and passed chemical
    -- validation. canonical_smiles is non-null only for validated candidates.
    SELECT c.product_smiles
    INTO v_product_smiles
    FROM prediction_candidates AS c
    WHERE c.id = p_candidate_id
      AND c.prediction_id = p_prediction_id
      AND c.chemical_valid IS TRUE
      AND c.canonical_smiles IS NOT NULL
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'candidate % is not a chemically valid candidate for prediction %',
            p_candidate_id, p_prediction_id
            USING ERRCODE = 'P0001';
    END IF;

    -- Clear any previous selection. The partial unique index guarantees at
    -- most one selected row; treat a larger affected count as corruption.
    UPDATE prediction_candidates AS c
    SET is_selected = FALSE
    WHERE c.prediction_id = p_prediction_id
      AND c.is_selected IS TRUE;
    GET DIAGNOSTICS v_rows_cleared = ROW_COUNT;
    IF v_rows_cleared > 1 THEN
        RAISE EXCEPTION 'prediction % has multiple selected candidates',
            p_prediction_id
            USING ERRCODE = 'P0001';
    END IF;

    -- Select the requested candidate and require exactly one affected row.
    UPDATE prediction_candidates AS c
    SET is_selected = TRUE
    WHERE c.id = p_candidate_id
      AND c.prediction_id = p_prediction_id
      AND c.chemical_valid IS TRUE
      AND c.canonical_smiles IS NOT NULL;
    GET DIAGNOSTICS v_rows_updated = ROW_COUNT;
    IF v_rows_updated <> 1 THEN
        RAISE EXCEPTION
            'expected exactly one candidate row to be selected, updated %',
            v_rows_updated
            USING ERRCODE = 'P0001';
    END IF;

    -- Synchronize the legacy authoritative single-product column in the same
    -- transaction and require exactly one affected prediction row.
    UPDATE predictions AS p
    SET prediction = v_product_smiles
    WHERE p.id = p_prediction_id;
    GET DIAGNOSTICS v_rows_updated = ROW_COUNT;
    IF v_rows_updated <> 1 THEN
        RAISE EXCEPTION
            'expected exactly one prediction row to be updated, updated %',
            v_rows_updated
            USING ERRCODE = 'P0001';
    END IF;

    RETURN QUERY SELECT p_prediction_id, p_candidate_id, v_product_smiles;
END;
$$;
```

Call the function inside one transaction and commit only after it succeeds (or let the driver's transaction context commit on success and roll back on exception):

```sql
BEGIN;
SELECT * FROM select_prediction_candidate(:prediction_id, :candidate_id);
COMMIT;
-- On any raised exception or failed validation: ROLLBACK; never commit partial writes.
```

Safety requirements for any equivalent application/ORM implementation:

1. **Belongs to prediction:** Filter by both `id = :candidate_id` and `prediction_id = :prediction_id`; a candidate owned by another prediction must be rejected.
2. **Passed chemical validation:** Require `chemical_valid IS TRUE` (and a non-null `canonical_smiles`) before selection; never select an unvalidated or invalid candidate.
3. **Exact row counts:** Clearing the previous selection affects `0` or `1` rows; the target candidate update and the `predictions.prediction` update must each affect exactly `1` row, otherwise raise an error and roll back.
4. **Atomic synchronization:** Update `is_selected` and `predictions.prediction` in the same database transaction; never commit one without the other.
5. **Concurrency:** Lock the parent `predictions` row with `FOR UPDATE` before touching candidate flags so concurrent selection requests for the same prediction serialize in a consistent lock order (parent prediction first, then candidate rows). The partial unique index `idx_prediction_candidates_selected` remains a database backstop; retry transient serialization/deadlock failures only after a full rollback.
6. **Rollback:** Any exception, missing prediction, wrong-owner candidate, invalid candidate, or unexpected row count must abort/roll back the entire transaction; callers must not swallow the error or commit a partial selection.

---

## 10. Backward compatibility summary

- **Existing tables unchanged:** `predictions` keeps `prediction TEXT NOT NULL`, `confidence`, `prediction_mechanism`, `prediction_metadata`, validation fields, warnings, model fields, timestamps, constraints, and indexes.
- **Legacy rows valid with zero candidates:** old predictions simply have no `prediction_candidates` rows; all readers fall back to `predictions.prediction`.
- **Selected product remains in `predictions.prediction`:** existing API responses, verification, explanation, human-review payloads, and Streamlit display continue to work without candidate awareness.
- **Ranking fields nullable:** `ranking_score`, `ranking_breakdown`, and `ranking_reasons` can be `NULL` indefinitely for Phase 1/2 rows; adding Phase 3 data requires no schema rewrite.
- **No duplicate workflow metadata:** workflow and input context remain on `workflow_runs`/`predictions`, preventing drift between parent and candidate copies.
- **Raw score semantics preserved:** `model_score` is stored as-is (possibly negative); it is never treated as a probability, never range-checked as `[0, 1]`, and never copied into `predictions.confidence`.
- **Authorization unchanged:** candidates are reached through `predictions.workflow_run_id -> workflow_runs.user_id`, matching existing user-scoped queries and the authenticated `/predict` route.

---

## 11. Phase boundary confirmation

Phase 1 delivers only this design document and the non-persistent adapter boundary. **No Phase 2 work has started:** no `PredictionCandidate` ORM model, no `prediction_candidates` table, no Alembic revision, no candidate validation, no candidate persistence calls, no ranking, no dynamic weights, and no candidate-selection UI were added.
