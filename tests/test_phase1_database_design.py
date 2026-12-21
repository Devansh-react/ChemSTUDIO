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
