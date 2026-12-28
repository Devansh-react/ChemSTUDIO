"""Golden Dataset end-to-end verification through the real ChemStudio APIs.

This module uses the actual SARS-CoV-2 paper PDF, the real upload/ingestion
pipeline, PostgreSQL/pgvector retrieval, and the real ``/predict`` endpoint.
Predictions are never fabricated: when the remote model is unavailable the
test asserts the documented honest-failure contract instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.golden_dataset.retrieval_eval import build_cases, squash

DATASET_DIR = Path(__file__).parent / "golden_dataset"
PDF_PATH = DATASET_DIR / "source" / "test_pdf_SARS-CoV-2.pdf"
METADATA_PATH = DATASET_DIR / "metadata.json"
REACTIONS_PATH = DATASET_DIR / "reactions.json"
QA_PATH = DATASET_DIR / "retrieval_qa.json"
RESULTS_DIR = Path(__file__).parents[1] / "test-results"

EXPECTED_SHA256 = (
    "41d2d36686fc6d6adca31adb32ec93d2dfe5f5b4973f3931a23e8f25126a198e"
)
EXPECTED_PAGES = 22
EXPECTED_CHUNKS = 89


def _load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _register(client, prefix: str) -> dict:
    response = client.post(
        "/auth/register",
        json={
            "email": f"{prefix}_{uuid4().hex[:12]}@example.com",
            "password": "SecurePass123!",
            "full_name": "Golden Dataset E2E",
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    scoped = client.post(
        "/auth/api-keys",
        headers={"X-API-Key": payload["api_key"]["api_key"]},
        json={
            "name": "Golden E2E document + prediction key",
            "scopes": [
                "predict",
                "documents:read",
                "documents:write",
                "reviews:read",
                "reviews:write",
            ],
        },
    )
    assert scoped.status_code == 200, scoped.text
    return {
        "user_id": payload["user"]["id"],
        "headers": {"X-API-Key": scoped.json()["api_key"]},
    }


def _upload_pdf(client, headers: dict[str, str]):
    with PDF_PATH.open("rb") as handle:
        return client.post(
            "/documents/upload",
            headers=headers,
            files={"file": (PDF_PATH.name, handle, "application/pdf")},
        )


def _db_counts(engine, document_id: str, user_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as connection:
        for name, sql in {
            "pages": (
                "SELECT count(*) FROM document_pages "
                "WHERE document_id = :id AND user_id = :uid"
            ),
            "chunks": (
                "SELECT count(*) FROM document_chunks "
                "WHERE document_id = :id AND user_id = :uid"
            ),
            "embeddings": (
                "SELECT count(*) FROM document_embeddings "
                "WHERE document_id = :id AND user_id = :uid"
            ),
            "manifests": (
                "SELECT count(*) FROM index_manifests "
                "WHERE document_id = :id AND user_id = :uid"
            ),
            "manifest_chunks": (
                "SELECT count(*) FROM index_manifest_chunks mc "
                "JOIN index_manifests m ON m.id = mc.manifest_id "
                "WHERE m.document_id = :id AND m.user_id = :uid"
            ),
        }.items():
            counts[name] = int(
                connection.execute(
                    text(sql), {"id": document_id, "uid": user_id}
                ).scalar_one()
            )
    return counts


def _pdf_page_texts() -> dict[int, str]:
    from pypdf import PdfReader

    reader = PdfReader(str(PDF_PATH))
    return {
        index + 1: page.extract_text() or ""
        for index, page in enumerate(reader.pages)
    }


@pytest.fixture(scope="module")
def golden(api_client):
    """Register two users and ingest the paper once for the whole module."""
    owner = _register(api_client, "golden_owner")
    stranger = _register(api_client, "golden_stranger")

    response = _upload_pdf(api_client, owner["headers"])
    assert response.status_code == 201, response.text
    upload = response.json()
    document_id = upload["db_document_id"]

    detail = api_client.get(
        f"/documents/{document_id}", headers=owner["headers"]
    )
    assert detail.status_code == 200, detail.text

    chunks_response = api_client.get(
        f"/documents/{document_id}/chunks?limit=200",
        headers=owner["headers"],
    )
    assert chunks_response.status_code == 200, chunks_response.text
    chunks_payload = chunks_response.json()

    yield {
        "owner": owner,
        "stranger": stranger,
        "upload": upload,
        "document_id": document_id,
        "detail": detail.json(),
        "chunks": chunks_payload["items"],
        "chunks_total": chunks_payload["total"],
        "chunks_version": chunks_payload["indexing_version"],
    }

    api_client.delete(
        f"/documents/{document_id}", headers=owner["headers"]
    )


def test_golden_dataset_is_source_grounded_and_rdkit_valid():
    from rdkit import Chem
    from rdkit.Chem import Descriptors, rdMolDescriptors

    assert PDF_PATH.exists(), f"Missing source PDF: {PDF_PATH}"
    assert hashlib.sha256(PDF_PATH.read_bytes()).hexdigest() == EXPECTED_SHA256

    metadata = _load_json(METADATA_PATH)
    reactions = _load_json(REACTIONS_PATH)
    qa = _load_json(QA_PATH)

    assert metadata["source"]["sha256"] == EXPECTED_SHA256
    assert metadata["source"]["size_bytes"] == PDF_PATH.stat().st_size
    assert metadata["source"]["page_count"] == EXPECTED_PAGES
    assert metadata["paper"]["doi"] == "10.1039/d3md00056g"
    assert metadata["counts"]["reactions"] == len(reactions) == 15
    assert metadata["counts"]["qa"] == len(qa) == 30
    assert 20 <= len(qa) <= 30
    # The dataset records the RDKit version used at extraction time. CI may
    # install a newer release, so validate behavior below rather than pinning
    # the environment to that exact version.
    assert isinstance(metadata["extraction"]["rdkit_version"], str)
    assert metadata["extraction"]["rdkit_version"].strip()

    reaction_ids = [record["reaction_id"] for record in reactions]
    assert len(reaction_ids) == len(set(reaction_ids))

    manual_flags = {
        record["reaction_id"]
        for record in reactions
        if record["requires_manual_verification"]
    }
    assert manual_flags == {"RXN_013", "RXN_014"}

    for record in reactions:
        assert record["source_page"] in range(1, EXPECTED_PAGES + 1)
        assert record["source_passage"].strip()
        assert record["source_passages"]
        assert len(record["source_passages"]) == len(
            record["source_passage_pages"]
        )
        if record["requires_manual_verification"]:
            assert record["validation_status"] == "requires_manual_verification"
        else:
            assert record["validation_status"] == "validated"

        for label, smiles in [
            ("product", record["product_smiles"]),
            *[
                (f"reactant[{index}]", value)
                for index, value in enumerate(record["reactant_smiles"])
            ],
        ]:
            mol = Chem.MolFromSmiles(smiles)
            assert mol is not None, (
                f"{record['reaction_id']} {label} is not valid SMILES: {smiles}"
            )
            canonical = Chem.MolToSmiles(mol)
            if label == "product":
                assert canonical == record["canonical_product_smiles"]
                assert rdMolDescriptors.CalcMolFormula(mol) == (
                    record["product_formula"]
                )
                assert round(Descriptors.MolWt(mol), 2) == (
                    record["product_molecular_weight"]
                )
                if record["paper_formula"]:
                    assert record["paper_formula"] == record["product_formula"]
                    assert record["formula_matches_paper"] is True
            else:
                expected = record["canonical_reactant_smiles"][int(label[9:-1])]
                assert canonical == expected

    question_ids = [item["question_id"] for item in qa]
    assert len(question_ids) == len(set(question_ids))
    assert {item["difficulty"] for item in qa} <= {"easy", "medium", "hard"}

    page_texts = _pdf_page_texts()
    assert len(page_texts) == EXPECTED_PAGES
    for item in qa:
        assert item["expected_answer"].strip()
        assert item["expected_keywords"]
        assert 1 <= item["source_page"] <= EXPECTED_PAGES
        haystack = squash(page_texts[item["source_page"]])
        assert squash(item["source_passage"]) in haystack, (
            f"{item['question_id']} passage is not on PDF page "
            f"{item['source_page']}"
        )


def test_upload_parses_chunks_embeds_and_activates_manifest(
    golden, test_engine
):
    upload = golden["upload"]
    document_id = golden["document_id"]
    owner_id = golden["owner"]["user_id"]

    assert upload["document_id"] == EXPECTED_SHA256
    assert upload["total_pages"] == EXPECTED_PAGES
    assert upload["chunks_created"] == EXPECTED_CHUNKS
    assert upload["ingestion_status"] == "completed"
    assert upload["indexing_status"] == "indexed"
    assert upload["indexing_version"] == "v1"
    assert upload["reused"] is False
    assert upload["repaired"] is False

    assert golden["detail"]["index_counts"] == {
        "embeddings": EXPECTED_CHUNKS,
        "chunks": EXPECTED_CHUNKS,
        "pages": EXPECTED_PAGES,
        "manifests": 1,
    }
    assert golden["chunks_total"] == EXPECTED_CHUNKS
    assert golden["chunks_version"] == "v1"
    assert len(golden["chunks"]) == EXPECTED_CHUNKS

    chunk_ids = [chunk["chunk_id"] for chunk in golden["chunks"]]
    assert len(chunk_ids) == len(set(chunk_ids))
    assert {chunk["page_number"] for chunk in golden["chunks"]} == set(
        range(1, EXPECTED_PAGES + 1)
    )
    for chunk in golden["chunks"]:
        assert chunk["text"].strip()
        assert chunk["token_count"] > 0
        assert re.fullmatch(r"[0-9a-f]{64}", chunk["content_hash"])

    assert _db_counts(test_engine, document_id, owner_id) == {
        "pages": EXPECTED_PAGES,
        "chunks": EXPECTED_CHUNKS,
        "embeddings": EXPECTED_CHUNKS,
        "manifests": 1,
        "manifest_chunks": EXPECTED_CHUNKS,
    }

    with test_engine.connect() as connection:
        manifest = connection.execute(
            text(
                "SELECT status, expected_chunk_count, embedding_dimension, "
                "indexing_version FROM index_manifests "
                "WHERE document_id = :id AND user_id = :uid"
            ),
            {"id": document_id, "uid": owner_id},
        ).one()
        assert manifest.status == "complete"
        assert manifest.expected_chunk_count == EXPECTED_CHUNKS
        assert manifest.embedding_dimension == 384
        assert manifest.indexing_version == "v1"

        row = connection.execute(
            text(
                "SELECT ingestion_status, indexing_status, indexing_version, "
                "total_pages, chunk_count FROM documents "
                "WHERE id = :id AND user_id = :uid"
            ),
            {"id": document_id, "uid": owner_id},
        ).one()
        assert row.ingestion_status == "completed"
        assert row.indexing_status == "indexed"
        assert row.indexing_version == "v1"
        assert row.total_pages == EXPECTED_PAGES
        assert row.chunk_count == EXPECTED_CHUNKS


def test_duplicate_reupload_reuses_active_index(golden, api_client, test_engine):
    owner = golden["owner"]
    document_id = golden["document_id"]
    before = _db_counts(test_engine, document_id, owner["user_id"])

    response = _upload_pdf(api_client, owner["headers"])
    assert response.status_code == 201, response.text
    payload = response.json()

    assert payload["db_document_id"] == document_id
    assert payload["document_id"] == EXPECTED_SHA256
    assert payload["reused"] is True
    assert payload["repaired"] is False
    assert payload["ingestion_status"] == "completed"
    assert payload["indexing_status"] == "indexed"
    assert payload["indexing_version"] == "v1"
    assert payload["chunks_created"] == EXPECTED_CHUNKS

    after = _db_counts(test_engine, document_id, owner["user_id"])
    assert after == before


def test_reindex_repairs_a_missing_embedding(golden, api_client, test_engine):
    owner = golden["owner"]
    document_id = golden["document_id"]
    owner_id = owner["user_id"]

    with test_engine.begin() as connection:
        deleted = connection.execute(
            text(
                "DELETE FROM document_embeddings WHERE id = ("
                "SELECT id FROM document_embeddings "
                "WHERE document_id = :id AND user_id = :uid LIMIT 1)"
            ),
            {"id": document_id, "uid": owner_id},
        ).rowcount
    assert deleted == 1
    assert (
        _db_counts(test_engine, document_id, owner_id)["embeddings"]
        == EXPECTED_CHUNKS - 1
    )

    response = api_client.post(
        f"/documents/{document_id}/reindex", headers=owner["headers"]
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["reused"] is True
    assert payload["repaired"] is True
    assert payload["indexing_version"] == "v1"
    assert payload["chunks_created"] == EXPECTED_CHUNKS

    counts = _db_counts(test_engine, document_id, owner_id)
    assert counts["embeddings"] == EXPECTED_CHUNKS
    assert counts["chunks"] == EXPECTED_CHUNKS
    assert counts["manifests"] == 1
    assert counts["manifest_chunks"] == EXPECTED_CHUNKS


def test_golden_retrieval_labels_every_question_and_ranks_real_chunks(
    golden,
):
    from tools.retrieval.evaluation import compare_strategies
    from tools.retrieval.evaluation import (
        dense_strategy,
        hybrid_strategy,
        sparse_strategy,
    )

    qa = _load_json(QA_PATH)
    owner_id = golden["owner"]["user_id"]
    document_id = golden["document_id"]
    cases = build_cases(
        qa,
        golden["chunks"],
        user_id=owner_id,
        document_ids=[document_id],
    )

    assert len(cases) == len(qa) == 30
    assert all(case["relevant_chunk_ids"] for case in cases)
    known_chunk_ids = {
        chunk["chunk_id"] for chunk in golden["chunks"]
    }
    assert all(
        set(case["relevant_chunk_ids"]) <= known_chunk_ids for case in cases
    )

    k = 30
    strategies = {
        "dense": dense_strategy(owner_id, k=k),
        "sparse": sparse_strategy(owner_id, k=k),
        "hybrid": hybrid_strategy(owner_id, k=k),
    }
    if os.getenv("GOLDEN_RUN_RERANK") == "1":
        from tools.retrieval.evaluation import hybrid_rerank_strategy

        strategies["hybrid_rerank"] = hybrid_rerank_strategy(
            owner_id, k=k, top_k=10
        )

    report = compare_strategies(cases, strategies, k_values=(5, 10))

    for name in strategies:
        result = report["strategies"][name]
        assert "error" not in result, f"{name} evaluation failed: {result}"
        assert result["aggregate"]["cases"] == len(cases)
        for case_result in result["per_case"]:
            assert case_result["retrieved_chunk_ids"], (
                f"{name} returned no results for {case_result['case_id']}"
            )
            assert set(case_result["retrieved_chunk_ids"]) <= known_chunk_ids

    hybrid = report["strategies"]["hybrid"]["aggregate"]
    assert hybrid["recall@10"] >= 0.4
    assert hybrid["mrr"] >= 0.25

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    artifact = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_sha256": EXPECTED_SHA256,
        "user_id": owner_id,
        "document_id": document_id,
        "chunks": len(golden["chunks"]),
        "qa_cases": len(cases),
        "k_values": report["k_values"],
        "leaderboard": report["leaderboard"],
        "strategies": report["strategies"],
        "rerank_enabled": "hybrid_rerank" in strategies,
    }
    (RESULTS_DIR / "golden_retrieval_evaluation.json").write_text(
        json.dumps(artifact, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def test_ownership_isolation_and_invalid_inputs(golden, api_client):
    owner = golden["owner"]
    stranger = golden["stranger"]
    document_id = golden["document_id"]

    assert api_client.get(
        f"/documents/{document_id}", headers=stranger["headers"]
    ).status_code == 404
    assert api_client.get(
        f"/documents/{document_id}/chunks", headers=stranger["headers"]
    ).status_code == 404
    assert api_client.delete(
        f"/documents/{document_id}", headers=stranger["headers"]
    ).status_code == 404
    assert api_client.post(
        "/predict",
        headers=stranger["headers"],
        json={
            "reactants": "Cn1c(=O)c2[nH]cnc2n(C)c1=O",
            "mechanism": "SN2",
            "conditions": {},
            "document_ids": [document_id],
        },
    ).status_code == 404

    wrong_extension = api_client.post(
        "/documents/upload",
        headers=owner["headers"],
        files={"file": ("notes.txt", b"not a pdf", "text/plain")},
    )
    assert wrong_extension.status_code == 415

    wrong_content_type = api_client.post(
        "/documents/upload",
        headers=owner["headers"],
        files={"file": ("paper.pdf", b"%PDF-1.4", "text/plain")},
    )
    assert wrong_content_type.status_code == 415

    missing_chunks = api_client.get(
        f"/documents/{uuid4()}/chunks", headers=owner["headers"]
    )
    assert missing_chunks.status_code == 404


def test_prediction_uses_document_scope_and_never_fabricates(
    golden, api_client, monkeypatch
):
    from rdkit import Chem

    # The LLM fallback and the LLM-based verifier are independent features with
    # their own tests. Disable/fail them fast here so this test measures the
    # reaction-model integration instead of external provider latency.
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "0")

    import agents.explainer as explainer
    import tools.verification.Context_verifier as context_verifier
    import tools.verification.mechaism_verifier as mechanism_verifier

    def _llm_unavailable(*_args, **_kwargs):
        raise RuntimeError("LLM providers disabled for the Golden E2E test.")

    monkeypatch.setattr(context_verifier, "call_llm", _llm_unavailable)
    monkeypatch.setattr(mechanism_verifier, "call_llm", _llm_unavailable)
    monkeypatch.setattr(explainer, "call_llm", _llm_unavailable)

    reactions = _load_json(REACTIONS_PATH)
    reaction = next(
        record for record in reactions if record["reaction_id"] == "RXN_004"
    )
    owner = golden["owner"]
    document_id = golden["document_id"]

    response = api_client.post(
        "/predict",
        headers=owner["headers"],
        json={
            "reactants": ".".join(reaction["canonical_reactant_smiles"]),
            "mechanism": "SN2",
            "conditions": reaction["conditions"],
            "document_ids": [document_id],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()

    verification = body.get("verification") or {}
    retrieved = (body.get("metadata") or {}).get("retrieved_context") or []
    assert retrieved, "Prediction did not retrieve any source chunks."
    assert all(
        item["metadata"]["db_document_id"] == document_id
        for item in retrieved
    )
    assert all(item["metadata"]["page_number"] in range(1, 23) for item in retrieved)

    if body["success"]:
        assert body["prediction"]
        mol = Chem.MolFromSmiles(body["prediction"])
        assert mol is not None, (
            f"Prediction is not valid SMILES: {body['prediction']!r}"
        )
        # The deployed models may omit a confidence score. The API must pass
        # that through as null rather than inventing a number.
        if body["confidence"] is not None:
            assert 0.0 <= body["confidence"] <= 1.0
        assert set(verification.get("results") or {}) == {
            "product_validation",
            "retrieved_context_validation",
            "mechanism_validation",
        }, verification
        assert set(verification.get("scores") or {}) == {
            "context_score",
            "mechanism_score",
        }, verification
    else:
        # The remote model is optional. When it is unavailable, the API must
        # fail honestly instead of returning a fabricated product.
        assert body["prediction"] is None
        assert any(
            "Prediction service unavailable" in warning
            for warning in body["warnings"]
        )

    matches_paper = None
    if body["prediction"]:
        predicted_mol = Chem.MolFromSmiles(body["prediction"])
        paper_mol = Chem.MolFromSmiles(reaction["canonical_product_smiles"])
        if predicted_mol is not None and paper_mol is not None:
            matches_paper = (
                Chem.MolToInchiKey(predicted_mol)
                == Chem.MolToInchiKey(paper_mol)
            )

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    artifact = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model_endpoint": os.getenv("MODEL_ENDPOINT")
        or "default-settings",
        "reaction_id": reaction["reaction_id"],
        "paper_product": reaction["canonical_product_smiles"],
        "success": body["success"],
        "prediction": body["prediction"],
        "confidence": body["confidence"],
        "matches_paper_product": matches_paper,
        "warnings": body["warnings"],
        "verification": verification,
        "retrieved_chunks": len(retrieved),
        "retrieved_pages": sorted(
            {item["metadata"]["page_number"] for item in retrieved}
        ),
    }
    (RESULTS_DIR / "golden_prediction_e2e.json").write_text(
        json.dumps(artifact, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def test_deleted_document_is_excluded_from_retrieval(api_client):
    from database.retrieval_repository import dense_search, sparse_search
    from uuid import UUID

    user = _register(api_client, "golden_delete")
    response = _upload_pdf(api_client, user["headers"])
    assert response.status_code == 201, response.text
    document_id = response.json()["db_document_id"]

    before = dense_search(
        user_id=user["user_id"],
        document_ids=[document_id],
        query="antiviral IC50 Mpro RdRp",
        k=5,
    )
    assert before

    deleted = api_client.delete(
        f"/documents/{document_id}", headers=user["headers"]
    )
    assert deleted.status_code == 202, deleted.text
    deletion = deleted.json()
    assert deletion["deletion_status"] in {
        "deletion_pending",
        "deleted",
    }
    assert UUID(deletion["cleanup_job_id"])

    assert api_client.get(
        f"/documents/{document_id}", headers=user["headers"]
    ).status_code == 404
    assert dense_search(
        user_id=user["user_id"],
        document_ids=[document_id],
        query="antiviral IC50 Mpro RdRp",
        k=5,
    ) == []
    assert sparse_search(
        user_id=user["user_id"],
        document_ids=[document_id],
        query="antiviral IC50 Mpro RdRp",
        k=5,
    ) == []
