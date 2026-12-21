"""Integration tests for PDF ingestion persistence.

The Chroma/BM25 indexing itself is replaced with a fake so these tests stay
fast and deterministic; PostgreSQL persistence is exercised for real.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

from graph.state import create_prediction_state
from services import pdf_inestion_services as ingestion
from services.indexing_config import build_deterministic_chunk_id, chunk_content_hash
from database.database import Database
from database.models import User
from database.service import DatabaseService


PDF_FIXTURE = Path(__file__).parents[1] / "test_literature.pdf"
FAKE_CHUNK_TEXT = "SN2 reactions are favored by polar aprotic solvents such as DMF."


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
        page_content=FAKE_CHUNK_TEXT,
        metadata={
            "chunk_id": chunk_id,
            "page": 0,
            "chunk_index": 0,
            "section_heading": None,
            "char_start": None,
            "char_end": None,
            "chunk_char_count": 246,
            "content_hash": "a" * 64,
        },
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
                "SELECT id, ingestion_status, chunk_count, indexing_version "
                "FROM documents WHERE user_id = :user_id"
            ),
            {"user_id": ingestion_env["user_id"]},
        ).one()
        assert document.ingestion_status == "completed"
        assert document.chunk_count == 1
        assert document.indexing_version == "v1"

        chunk = conn.execute(
            text(
                "SELECT chunk_id, page_number, content_hash, user_id, indexing_version "
                "FROM document_chunks WHERE document_id = :document_id"
            ),
            {"document_id": document.id},
        ).one()
        expected_chunk_id = build_deterministic_chunk_id(
            user_id=str(ingestion_env["user_id"]),
            document_id=str(document.id),
            indexing_version="v1",
            chunk_index=0,
            content_hash=chunk_content_hash(FAKE_CHUNK_TEXT),
        )
        assert chunk.chunk_id == expected_chunk_id
        assert chunk.chunk_id != ingestion_env["chunk_id"]
        assert chunk.user_id == ingestion_env["user_id"]
        assert chunk.indexing_version == "v1"
        assert chunk.page_number == 1
        assert chunk.content_hash == chunk_content_hash(FAKE_CHUNK_TEXT)


def test_reupload_reuses_document_and_chunks(ingestion_env, monkeypatch, tmp_path):
    ingest_calls = {"count": 0}

    def fake_ingest(path):
        ingest_calls["count"] += 1
        return _fake_ingest_result(
            ingestion_env["checksum"], ingestion_env["chunk_id"]
        )

    monkeypatch.setattr(ingestion, "ingest_pdf", fake_ingest)
    state = create_prediction_state(
        "CCBr.[Na+].[C-]#N", {}, "SN2", [ingestion_env["pdf_path"]]
    )

    second_path = tmp_path / f"reupload_{uuid4().hex[:8]}.pdf"
    shutil.copyfile(PDF_FIXTURE, second_path)
    second_state = create_prediction_state(
        "CCBr.[Na+].[C-]#N", {}, "SN2", [str(second_path)]
    )

    first = ingestion.pdf_upload(state, str(ingestion_env["user_id"]))
    second = ingestion.pdf_upload(second_state, str(ingestion_env["user_id"]))

    assert first["pdf_ingested"] is True
    assert second["pdf_ingested"] is True
    assert ingest_calls["count"] == 1
    assert second["ingestion_results"][0]["reused"] is True
    assert second["ingestion_results"][0]["chunks_created"] == 1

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


def test_document_lookup_prefers_completed_duplicate(ingestion_env):
    """Legacy duplicates must resolve to the usable completed row."""
    engine = ingestion_env["engine"]
    user_id = ingestion_env["user_id"]
    checksum = "b" * 64
    now = datetime.now(timezone.utc)

    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uq_documents_user_checksum_active"))

    try:
        with engine.begin() as conn:
            completed_id = conn.execute(
                text(
                    "INSERT INTO documents ("
                    "id, user_id, filename, object_key, file_size_bytes, "
                    "checksum_sha256, ingestion_status, indexing_status, "
                    "deletion_status, chunk_count, "
                    "bm25_indexed, metadata, created_at, updated_at"
                    ") VALUES ("
                    ":id, :user_id, 'old.pdf', :completed_key, 1, :checksum, "
                    "'completed', 'indexed', 'active', 1, false, "
                    "'{}'::jsonb, :created_at, :created_at"
                    ") RETURNING id"
                ),
                {
                    "id": uuid4(),
                    "user_id": user_id,
                    "completed_key": f"{user_id}/old.pdf",
                    "checksum": checksum,
                    "created_at": now - timedelta(days=1),
                },
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO documents ("
                    "id, user_id, filename, object_key, file_size_bytes, "
                    "checksum_sha256, ingestion_status, indexing_status, "
                    "deletion_status, chunk_count, "
                    "bm25_indexed, metadata, created_at, updated_at"
                    ") VALUES ("
                    ":id, :user_id, 'new.pdf', :failed_key, 1, :checksum, "
                    "'failed', 'failed', 'active', 0, false, "
                    "'{}'::jsonb, :created_at, :created_at"
                    ")"
                ),
                {
                    "id": uuid4(),
                    "user_id": user_id,
                    "failed_key": f"{user_id}/new.pdf",
                    "checksum": checksum,
                    "created_at": now,
                },
            )

        service = DatabaseService(ingestion_env["db"])
        document = asyncio.run(
            service.get_document_by_checksum(user_id, checksum)
        )

        assert document is not None
        assert document.id == completed_id
        assert document.ingestion_status == "completed"
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM documents "
                    "WHERE user_id = :user_id AND checksum_sha256 = :checksum"
                ),
                {"user_id": user_id, "checksum": checksum},
            )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "uq_documents_user_checksum_active "
                    "ON documents (user_id, checksum_sha256) "
                    "WHERE deleted_at IS NULL"
                )
            )
