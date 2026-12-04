"""Integration tests for PDF ingestion persistence.

The Chroma/BM25 indexing itself is replaced with a fake so these tests stay
fast and deterministic; PostgreSQL persistence is exercised for real.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

from graph.state import create_prediction_state
from services import pdf_inestion_services as ingestion
from database.database import Database
from database.models import User
from database.service import DatabaseService


PDF_FIXTURE = Path(__file__).parents[1] / "test_literature.pdf"


def _create_user(test_engine) -> UUID:
    email = f"ingest_{uuid4().hex[:12]}@example.com"
    with test_engine.begin() as conn:
        user_id = conn.execute(
            insert(User)
            .values(email=email, hashed_password="x")
            .returning(User.id)
        ).scalar_one()
    return user_id


def _fake_ingest_result(checksum: str, chunk_id: str) -> dict:
    chunk = SimpleNamespace(
        metadata={
            "chunk_id": chunk_id,
            "page": 0,
            "chunk_index": 0,
            "section_heading": None,
            "char_start": None,
            "char_end": None,
            "chunk_char_count": 246,
            "content_hash": "a" * 64,
        }
    )
    return {
        "document_id": checksum,
        "pdf_name": PDF_FIXTURE.name,
        "total_pages": 1,
        "chunks_created": 1,
        "chunks": [chunk],
        "chroma": {"received": 1, "indexed": 1, "skipped": 0},
        "bm25": {"received": 1, "indexed": 1, "skipped": 0},
    }


@pytest.fixture
def ingestion_env(tmp_path, test_engine, test_database_url, monkeypatch):
    user_id = _create_user(test_engine)
    db = Database(test_database_url)
    db.initialize()
    monkeypatch.setattr(ingestion, "db_service", DatabaseService(db))

    pdf_copy = tmp_path / f"literature_{uuid4().hex[:8]}.pdf"
    shutil.copyfile(PDF_FIXTURE, pdf_copy)
    checksum = ingestion.compute_sha256(str(pdf_copy))

    return {
        "user_id": user_id,
        "pdf_path": str(pdf_copy),
        "checksum": checksum,
        "chunk_id": f"chunk-{uuid4().hex}",
        "engine": test_engine,
        "db": db,
    }


def test_pdf_upload_persists_document_and_chunks(ingestion_env, monkeypatch):
    monkeypatch.setattr(
        ingestion,
        "ingest_pdf",
        lambda path: _fake_ingest_result(
            ingestion_env["checksum"], ingestion_env["chunk_id"]
        ),
    )
    state = create_prediction_state(
        "CCBr.[Na+].[C-]#N", {"solvent": "DMF"}, "SN2", [ingestion_env["pdf_path"]]
    )

    result = ingestion.pdf_upload(state, str(ingestion_env["user_id"]))

    assert result["pdf_ingested"] is True
    assert result["document_ids"] == [ingestion_env["checksum"]]
    assert result["warnings"] == []
    assert result["ingestion_results"][0]["success"] is True
    assert result["ingestion_results"][0]["chunks_created"] == 1
    json.dumps(result)  # state metadata must be JSON serializable

    with ingestion_env["engine"].connect() as conn:
        document = conn.execute(
            text(
                "SELECT id, ingestion_status, chunk_count FROM documents "
                "WHERE user_id = :user_id"
            ),
            {"user_id": ingestion_env["user_id"]},
        ).one()
        assert document.ingestion_status == "completed"
        assert document.chunk_count == 1

        chunk = conn.execute(
            text(
                "SELECT chunk_id, page_number, content_hash FROM document_chunks "
                "WHERE document_id = :document_id"
            ),
            {"document_id": document.id},
        ).one()
        assert chunk.chunk_id == ingestion_env["chunk_id"]
        assert chunk.page_number == 1
        assert chunk.content_hash == "a" * 64


def test_reupload_reuses_document_and_chunks(ingestion_env, monkeypatch):
    monkeypatch.setattr(
        ingestion,
        "ingest_pdf",
        lambda path: _fake_ingest_result(
            ingestion_env["checksum"], ingestion_env["chunk_id"]
        ),
    )
    state = create_prediction_state(
        "CCBr.[Na+].[C-]#N", {}, "SN2", [ingestion_env["pdf_path"]]
    )

    first = ingestion.pdf_upload(state, str(ingestion_env["user_id"]))
    second = ingestion.pdf_upload(state, str(ingestion_env["user_id"]))

    assert first["pdf_ingested"] is True
    assert second["pdf_ingested"] is True

    with ingestion_env["engine"].connect() as conn:
        document_count = conn.execute(
            text("SELECT count(*) FROM documents WHERE user_id = :user_id"),
            {"user_id": ingestion_env["user_id"]},
        ).scalar_one()
        chunk_count = conn.execute(
            text(
                "SELECT count(*) FROM document_chunks c "
                "JOIN documents d ON d.id = c.document_id "
                "WHERE d.user_id = :user_id"
            ),
            {"user_id": ingestion_env["user_id"]},
        ).scalar_one()

    assert document_count == 1
    assert chunk_count == 1


def test_same_pdf_can_be_ingested_by_two_users(
    ingestion_env, test_engine, monkeypatch
):
    second_user_id = _create_user(test_engine)
    monkeypatch.setattr(
        ingestion,
        "ingest_pdf",
        lambda path: _fake_ingest_result(
            ingestion_env["checksum"], ingestion_env["chunk_id"]
        ),
    )
    state = create_prediction_state(
        "CCBr.[Na+].[C-]#N", {}, "SN2", [ingestion_env["pdf_path"]]
    )

    first = ingestion.pdf_upload(state, str(ingestion_env["user_id"]))
    second = ingestion.pdf_upload(state, str(second_user_id))

    assert first["pdf_ingested"] is True
    assert second["pdf_ingested"] is True
    assert second["ingestion_results"][0]["success"] is True

    with ingestion_env["engine"].connect() as conn:
        documents = conn.execute(
            text(
                "SELECT d.id, count(c.id) AS chunk_rows FROM documents d "
                "LEFT JOIN document_chunks c ON c.document_id = d.id "
                "WHERE d.user_id IN (:first_user, :second_user) "
                "GROUP BY d.id"
            ),
            {
                "first_user": ingestion_env["user_id"],
                "second_user": second_user_id,
            },
        ).all()

    assert len(documents) == 2
    assert all(row.chunk_rows == 1 for row in documents)


def test_ingestion_failure_is_reported_not_raised(ingestion_env, monkeypatch):
    def broken_ingest(path):
        raise ValueError("corrupt PDF")

    monkeypatch.setattr(ingestion, "ingest_pdf", broken_ingest)
    state = create_prediction_state(
        "CCO", {}, "Oxidation", [ingestion_env["pdf_path"]]
    )

    result = ingestion.pdf_upload(state, str(ingestion_env["user_id"]))

    assert result["pdf_ingested"] is False
    assert result["document_ids"] == []
    assert result["ingestion_results"][0]["success"] is False
    assert any("Could not ingest" in warning for warning in result["warnings"])
