"""Compatibility checks for the Phase 1 additive database design document.

These tests intentionally do not create tables or run migrations. They verify
that Phase 1 left the production schema untouched and that the design document
covers the required additive candidate-storage contract.
"""

from __future__ import annotations

from pathlib import Path

from database.models import Base, Prediction

ROOT = Path(__file__).resolve().parents[1]
DESIGN_DOC = ROOT / "PHASE_1_DATABASE_DESIGN.md"


def test_phase1_does_not_add_candidate_table_or_migration():
    assert "predictions" in Base.metadata.tables
    assert "prediction_candidates" not in Base.metadata.tables

    schema_sql = (
        ROOT / "database" / "chem_process_studio_schema.sql"
    ).read_text(encoding="utf-8")
    assert "CREATE TABLE prediction_candidates" not in schema_sql

    migration_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "alembic" / "versions").glob("*.py")
    )
    assert "prediction_candidates" not in migration_text


def test_existing_prediction_single_product_columns_are_unchanged():
    table = Prediction.__table__

    assert {
        "id",
        "workflow_run_id",
        "attempt_no",
        "prediction",
        "confidence",
        "prediction_mechanism",
        "prediction_metadata",
        "validation_results",
        "validation_score",
        "warnings",
        "model_name",
        "model_version",
        "created_at",
        "completed_at",
    }.issubset(table.columns.keys())
    assert table.c.prediction.nullable is False
    assert table.c.workflow_run_id.nullable is False
    assert any(
        constraint.name == "uq_predictions_run_attempt"
        for constraint in table.constraints
    )
    assert any(
        index.name == "idx_predictions_run" for index in table.indexes
    )


def test_design_document_defines_additive_prediction_candidate_table():
    assert DESIGN_DOC.is_file()
    content = DESIGN_DOC.read_text(encoding="utf-8")

    required_tokens = [
        "PredictionCandidate",
        "prediction_candidates",
        "prediction_id",
        "model_rank",
        "product_smiles",
        "canonical_smiles",
        "model_score",
        "chemical_valid",
        "validation_results",
        "ranking_score",
        "ranking_breakdown",
        "ranking_reasons",
        "is_selected",
        "metadata",
        "created_at",
        "(prediction_id, model_rank)",
        "ON DELETE CASCADE",
        "uq_prediction_candidates_prediction_rank",
        "idx_prediction_candidates_prediction",
        "idx_prediction_candidates_selected",
    ]
    missing = [token for token in required_tokens if token not in content]
    assert missing == []


def test_design_document_covers_policies_compatibility_and_rollback():
    content = DESIGN_DOC.read_text(encoding="utf-8")
    normalized = content.lower()

    assert "phase 3" in normalized
    assert "nullable" in normalized
    assert "duplicate canonical smiles" in normalized
    assert "prediction.prediction" in normalized
    assert "selected product" in normalized
    assert "backward" in normalized
    assert "rollback" in normalized
    assert "no duplicate workflow metadata" in normalized
    assert "er diagram" in normalized
    assert "migration" in normalized
    assert "query" in normalized


def test_design_document_defines_candidate_foreign_key_exactly_once():
    content = DESIGN_DOC.read_text(encoding="utf-8")
    mapping = content.split("class PredictionCandidate", 1)[1].split(
        "```", 1
    )[0]

    # The foreign key must come from exactly one named ForeignKeyConstraint,
    # not an inline mapped_column(ForeignKey(...)) plus a table constraint.
    assert "ForeignKey(" not in mapping
    assert mapping.count("ForeignKeyConstraint(") == 1
    assert '["prediction_id"]' in mapping
    assert '["predictions.id"]' in mapping
    assert 'name="fk_prediction_candidates_prediction"' in mapping

    ddl = content.split("CREATE TABLE prediction_candidates", 1)[1].split(
        "```", 1
    )[0]
    assert ddl.count("FOREIGN KEY (prediction_id)") == 1
    assert "REFERENCES predictions (id) ON DELETE CASCADE" in ddl


def test_selection_transaction_is_atomic_validated_and_concurrency_safe():
    content = DESIGN_DOC.read_text(encoding="utf-8")
    function = content.split(
        "CREATE OR REPLACE FUNCTION select_prediction_candidate(", 1
    )[1].split("$$;", 1)[0]
    normalized = content.lower()

    # Serialize concurrent selections on the parent prediction row before
    # touching candidate rows.
    parent_lock = function.index("FROM predictions AS p")
    assert parent_lock < function.index("FOR UPDATE")
    assert parent_lock < function.index("UPDATE prediction_candidates")

    # Candidate ownership and chemical validation are enforced.
    assert "c.prediction_id = p_prediction_id" in function
    assert "c.chemical_valid IS TRUE" in function
    assert "c.canonical_smiles IS NOT NULL" in function

    # Every row-count outcome is checked, and both candidate flags and the
    # legacy predictions.prediction column are updated in the same function.
    assert (
        "GET DIAGNOSTICS v_rows_cleared = ROW_COUNT" in function
    )
    assert "IF v_rows_cleared > 1 THEN" in function
    assert function.count(
        "GET DIAGNOSTICS v_rows_updated = ROW_COUNT"
    ) >= 2
    assert function.count("IF v_rows_updated <> 1 THEN") >= 2
    assert "UPDATE prediction_candidates" in function
    assert "SET is_selected = TRUE" in function
    assert "UPDATE predictions AS p" in function
    assert "SET prediction = v_product_smiles" in function
    assert "RAISE EXCEPTION" in function

    # The old unsafe selection SQL that trusted IDs without validation or row
    # count checks is no longer documented as the selection procedure.
    assert "SET prediction = (\n    SELECT product_smiles" not in content

    for required in (
        "roll back",
        "belongs to prediction",
        "passed chemical validation",
        "exact row counts",
        "atomic synchronization",
        "concurrency",
    ):
        assert required in normalized
