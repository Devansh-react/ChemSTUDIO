"""DB integration tests for final prediction persistence.

Covers the Final Prototype persistence contract:
  - predictor-time attempt row is preserved as a historical record
  - final post-verifier attempt row stores the final/ranked prediction,
    verification status, ranking/selection metadata, mechanism inference and
    confidence assessment
  - the numeric ``confidence`` column stays NULL (no calibrated probability)
  - retrieval helpers return attempts in order and expose the final row
  - unverified fallbacks are persisted honestly (never relabeled verified)
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from agents.supervisor import SupervisorAgent
from database.database import Database
from database.service import DatabaseService
from graph.state import create_prediction_state


def _final_state() -> dict:
    state = create_prediction_state("CCO", {"oxidant": "PCC"}, "Oxidation")
    state["canonical_smiles"] = "CCO"
    state["prediction"] = "CC=O"
    state["confidence"] = 0.92
    state["prediction_metadata"] = {
        "model": "fake-reaction-model",
        "version": "test-version",
        "candidates": [
            {
                "model_rank": 1,
                "smiles": "CC=O",
                "model_score": -0.01,
            }
        ],
        "selected_model_rank": 1,
    }
    state["validation_results"] = {
        "smiles_validation": True,
        "product_validation": True,
    }
    state["validation_scores"] = {"overall": 0.88}
    return state


def test_final_prediction_row_preserves_history_and_records_final_metadata(
    test_database_url: str,
):
    async def scenario():
        db = Database(test_database_url)
        db.initialize()
        service = DatabaseService(db)
        try:
            user = await service.create_user(
                f"final_{uuid4().hex[:10]}@example.com", "unused-test-hash"
            )
            supervisor = SupervisorAgent(db_service=service, user_id=user.id)
            state = _final_state()

            await supervisor._create_workflow_run(state)
            await supervisor._store_prediction(state)

            # Post-verifier/finalization fields.
            state["original_prediction"] = "CC=O"
            state["selected_candidate"] = {
                "smiles": "CC=O",
                "rank_position": 1,
                "final_score": 91.0,
                "model_score": -0.01,
            }
            state["selection_metadata"] = {
                "selection_mode": "ranker_verified",
                "fallback_used": False,
                "selected_rank": 1,
            }
            state["verification_status"] = "verified"
            state["verification_metadata"] = {
                "status": "verified",
                "failure_reason": None,
            }
            state["product_ranking"] = {
                "candidates": [
                    {
                        "rank_position": 1,
                        "smiles": "CC=O",
                        "final_score": 91.0,
                    }
                ]
            }
            state["product_ranking_version"] = "product-ranker-v1"
            state["product_ranking_method"] = "weighted_linear"
            state["mechanism"] = "Oxidation"
            state["mechanism_inference"] = {
                "mechanism": "Oxidation",
                "confidence_level": "high",
                "evidence": [
                    "Oxidant detected in conditions: PCC.",
                    "Hydroxyl group detected in reactant.",
                ],
                "reasoning": "Strong structural evidence supports Oxidation.",
                "inference_only": True,
                "not_validation": True,
            }
            state["confidence_assessment"] = {
                "confidence_level": "high",
                "raw_index": 92.4,
                "calibrated_probability": None,
                "not_a_probability": True,
                "uncertainty_indicators": [],
            }
            state["validation_results"] = {
                "smiles_validation": True,
                "product_validation": True,
                "mechanism_validation": True,
            }
            state["validation_scores"] = {"overall": 0.91}
            state["warnings"] = ["sample warning"]
            await supervisor._store_final_prediction(state)

            run_id = supervisor.workflow_run_id
            assert run_id is not None

            rows = await service.get_predictions_for_run(run_id)
            assert [row.attempt_no for row in rows] == [1, 2]

            historical, final = rows

            # Historical predictor row is preserved unchanged.
            assert historical.prediction == "CC=O"
            assert historical.confidence == pytest.approx(0.92)
            assert historical.prediction_metadata["model"] == "fake-reaction-model"
            assert "finalized" not in historical.prediction_metadata
            assert historical.model_name == "fake-reaction-model"
            assert historical.model_version == "test-version"

            # Final row stores the post-verifier outcome.
            assert final.prediction == "CC=O"
            assert final.confidence is None
            assert final.prediction_mechanism == "Oxidation"
            assert final.model_name == "fake-reaction-model"
            assert final.model_version == "test-version"
            assert final.validation_score == pytest.approx(0.91)
            assert final.validation_results["mechanism_validation"] is True
            assert final.warnings == ["sample warning"]

            metadata = final.prediction_metadata
            assert metadata["finalized"] is True
            assert metadata["verification_status"] == "verified"
            assert metadata["original_prediction"] == "CC=O"
            assert metadata["selected_candidate"]["smiles"] == "CC=O"
            assert metadata["selected_candidate"]["final_score"] == 91.0
            assert metadata["selection_metadata"]["selection_mode"] == (
                "ranker_verified"
            )
            assert metadata["verification_metadata"]["status"] == "verified"
            assert metadata["product_ranking"]["candidates"][0]["final_score"] == 91.0
            assert metadata["product_ranking_version"] == "product-ranker-v1"
            assert metadata["product_ranking_method"] == "weighted_linear"
            assert metadata["mechanism_inference"]["mechanism"] == "Oxidation"
            assert metadata["mechanism_inference"]["inference_only"] is True
            assert metadata["mechanism_inference"]["not_validation"] is True
            assert metadata["confidence_assessment"]["confidence_level"] == "high"
            assert metadata["confidence_assessment"]["calibrated_probability"] is None
            assert metadata["confidence_assessment"]["not_a_probability"] is True
            # Predictor metadata (candidates etc.) is carried into the final row.
            assert metadata["candidates"][0]["model_score"] == -0.01
            assert metadata["selected_model_rank"] == 1

            # Retrieval helpers expose the final attempt as latest.
            latest = await service.get_latest_prediction_for_run(run_id)
            assert latest is not None
            assert latest.id == final.id
            by_id = await service.get_prediction(final.id)
            assert by_id is not None
            assert by_id.prediction == "CC=O"
            assert by_id.confidence is None
        finally:
            await db.close()

    asyncio.run(scenario())


def test_unverified_final_prediction_is_persisted_honestly(test_database_url: str):
    async def scenario():
        db = Database(test_database_url)
        db.initialize()
        service = DatabaseService(db)
        try:
            user = await service.create_user(
                f"unverified_{uuid4().hex[:10]}@example.com", "unused-test-hash"
            )
            supervisor = SupervisorAgent(db_service=service, user_id=user.id)
            state = _final_state()
            await supervisor._create_workflow_run(state)
            await supervisor._store_prediction(state)

            state["verification_status"] = "unverified"
            state["verification_metadata"] = {
                "status": "unverified",
                "failure_reason": "Ranked candidate verification failed.",
            }
            state["selected_candidate"] = {
                "smiles": "CC=O",
                "rank_position": 1,
                "final_score": 40.0,
            }
            state["mechanism_inference"] = {
                "mechanism": "Oxidation",
                "confidence_level": "low",
                "evidence": ["Oxidant detected in conditions: PCC."],
                "reasoning": "Weak structural evidence supports Oxidation.",
                "inference_only": True,
                "not_validation": True,
            }
            state["confidence_assessment"] = {
                "confidence_level": "low",
                "raw_index": 35.0,
                "calibrated_probability": None,
                "not_a_probability": True,
                "uncertainty_indicators": ["prediction_not_verified"],
            }
            state["validation_results"] = {
                "smiles_validation": True,
                "product_validation": False,
            }
            state["warnings"] = ["Verification failed; original returned unverified."]
            await supervisor._store_final_prediction(state)

            run_id = supervisor.workflow_run_id
            assert run_id is not None
            rows = await service.get_predictions_for_run(run_id)
            assert [row.attempt_no for row in rows] == [1, 2]
            final = rows[-1]

            assert final.prediction == "CC=O"
            assert final.confidence is None
            assert final.prediction_mechanism == "Oxidation"
            assert final.validation_results["product_validation"] is False
            assert final.warnings == [
                "Verification failed; original returned unverified."
            ]
            metadata = final.prediction_metadata
            assert metadata["finalized"] is True
            assert metadata["verification_status"] == "unverified"
            assert metadata["verification_metadata"]["status"] == "unverified"
            # Mechanism inference and non-probabilistic confidence remain
            # available, but neither implies verification or calibration.
            assert metadata["mechanism_inference"]["not_validation"] is True
            assert metadata["confidence_assessment"]["confidence_level"] == "low"
            assert (
                metadata["confidence_assessment"]["calibrated_probability"]
                is None
            )
            assert "prediction_not_verified" in metadata[
                "confidence_assessment"
            ]["uncertainty_indicators"]
        finally:
            await db.close()

    asyncio.run(scenario())


def test_store_final_prediction_skips_when_no_prediction(test_database_url: str):
    async def scenario():
        db = Database(test_database_url)
        db.initialize()
        service = DatabaseService(db)
        try:
            user = await service.create_user(
                f"empty_{uuid4().hex[:10]}@example.com", "unused-test-hash"
            )
            supervisor = SupervisorAgent(db_service=service, user_id=user.id)
            state = _final_state()
            await supervisor._create_workflow_run(state)
            await supervisor._store_prediction(state)

            state["prediction"] = None
            await supervisor._store_final_prediction(state)
            rows = await service.get_predictions_for_run(supervisor.workflow_run_id)
            assert len(rows) == 1
            assert rows[0].attempt_no == 1
        finally:
            await db.close()

    asyncio.run(scenario())
