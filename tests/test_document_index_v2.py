"""PostgreSQL/pgvector indexing, isolation, repair, and cleanup tests."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

from database.database import Database
from database.models import User
from database.retrieval_repository import dense_search, sparse_search
from database.service import DatabaseService
from graph.state import create_prediction_state
from services import pdf_inestion_services as ingestion
from services.document_cleanup_service import CleanupError, DocumentCleanupService
from services.indexing_config import next_indexing_version


PDF_FIXTURE = Path(__file__).parents[1] / "test_literature.pdf"
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def _create_user(test_engine, prefix: str = "index") -> UUID:
    email = f"{prefix}_{uuid4().hex[:12]}@example.com"
    with test_engine.begin() as conn:
        return conn.execute(
            insert(User)
            .values(email=email, hashed_password="x")
            .returning(User.id)
        ).scalar_one()


def _copy_fixture(tmp_path: Path, prefix: str) -> Path:
    destination = tmp_path / f"{prefix}_{uuid4().hex[:8]}.pdf"
    shutil.copyfile(PDF_FIXTURE, destination)
    return destination


def _upload(service: DatabaseService, pdf_path: Path, user_id: UUID) -> dict:
    state = create_prediction_state(
        "CCBr.[Na+].[C-]#N", {"solvent": "DMF"}, "SN2", [str(pdf_path)]
    )
    return ingestion.pdf_upload(state, str(user_id), service)


def _document_row(engine, document_id: UUID):
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT id, user_id, checksum_sha256, ingestion_status, "
                "indexing_status, indexing_version, chunk_count, "
                "deletion_status, object_key "
                "FROM documents WHERE id = :document_id"
            ),
            {"document_id": document_id},
        ).one()


def _index_counts(engine, document_id: UUID) -> dict[str, int]:
    with engine.connect() as conn:
        return {
            table: int(
                conn.execute(
                    text(
                        f"SELECT count(*) FROM {table} "
                        "WHERE document_id = :document_id"
                    ),
                    {"document_id": document_id},
                ).scalar_one()
            )
            for table in (
                "document_chunks",
                "document_embeddings",
                "document_pages",
                "index_manifests",
            )
        }


@pytest.fixture
def vector_env(tmp_path, test_engine, test_database_url):
    db = Database(test_database_url)
    db.initialize()
    service = DatabaseService(db)
    first_user = _create_user(test_engine, "vec_a")
    second_user = _create_user(test_engine, "vec_b")
    pdf_path = _copy_fixture(tmp_path, "literature")

    yield {
        "db": db,
        "service": service,
        "engine": test_engine,
        "first_user": first_user,
        "second_user": second_user,
        "pdf_path": pdf_path,
        "first": _upload(service, pdf_path, first_user),
        "second": _upload(service, pdf_path, second_user),
    }

    asyncio.run(db.close())


def test_same_checksum_is_isolated_per_user_and_retrieval_is_scoped(vector_env):
    first = vector_env["first"]["ingestion_results"][0]
    second = vector_env["second"]["ingestion_results"][0]
    first_document = UUID(first["db_document_id"])
    second_document = UUID(second["db_document_id"])

    assert first["success"] is True
    assert second["success"] is True
    assert first["document_id"] == second["document_id"]
    assert first_document != second_document
    assert _document_row(vector_env["engine"], first_document).user_id == (
        vector_env["first_user"]
    )
    assert _document_row(vector_env["engine"], second_document).user_id == (
        vector_env["second_user"]
    )

    dense_first = dense_search(
        user_id=vector_env["first_user"],
        document_ids=[str(first_document)],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    )
    sparse_first = sparse_search(
        user_id=vector_env["first_user"],
        document_ids=[str(first_document)],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    )

    assert dense_first
    assert sparse_first
    assert all(
        row["metadata"]["db_document_id"] == str(first_document)
        for row in dense_first + sparse_first
    )
    assert all(
        row["metadata"]["document_id"] == first["document_id"]
        for row in dense_first + sparse_first
    )

    # A valid user cannot reach another user's document even by guessing the
    # database UUID. Unknown or malformed IDs fail closed as well.
    assert dense_search(
        user_id=vector_env["first_user"],
        document_ids=[str(second_document)],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    ) == []
    assert sparse_search(
        user_id=vector_env["first_user"],
        document_ids=[str(second_document)],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    ) == []
    assert dense_search(
        user_id=vector_env["first_user"],
        document_ids=[first["document_id"]],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    ) == []

    # Omitting document IDs is still user-scoped; it must not bind a missing
    # expanding parameter or return the other user's chunks.
    dense_all = dense_search(
        user_id=vector_env["first_user"],
        document_ids=None,
        query="SN2 polar aprotic solvent DMF",
        k=10,
    )
    sparse_all = sparse_search(
        user_id=vector_env["first_user"],
        document_ids=None,
        query="SN2 polar aprotic solvent DMF",
        k=10,
    )
    assert dense_all
    assert sparse_all
    assert all(
        row["metadata"]["db_document_id"] == str(first_document)
        for row in dense_all + sparse_all
    )

    assert next_indexing_version(["v1"]) == "v2"


def test_manifest_repair_and_staged_rebuild_keep_active_version(
    vector_env, monkeypatch
):
    first = vector_env["first"]["ingestion_results"][0]
    document_id = UUID(first["db_document_id"])
    row = _document_row(vector_env["engine"], document_id)
    assert row.indexing_version == "v1"
    counts = _index_counts(vector_env["engine"], document_id)
    assert counts["document_chunks"] == row.chunk_count
    assert counts["document_embeddings"] == row.chunk_count
    assert counts["index_manifests"] == 1

    with vector_env["engine"].connect() as conn:
        expected = conn.execute(
            text(
                "SELECT chunk_id FROM document_chunks "
                "WHERE document_id = :document_id ORDER BY chunk_index LIMIT 1"
            ),
            {"document_id": document_id},
        ).scalar_one()
        manifest_chunks = conn.execute(
            text(
                "SELECT count(*) FROM index_manifest_chunks "
                "WHERE document_id = :document_id"
            ),
            {"document_id": document_id},
        ).scalar_one()
    assert manifest_chunks == row.chunk_count

    # Deleting one embedding must be repaired from stored chunks, without
    # extracting the PDF again.
    with vector_env["engine"].begin() as conn:
        conn.execute(
            text(
                "DELETE FROM document_embeddings WHERE chunk_id = :chunk_id"
            ),
            {"chunk_id": expected},
        )

    def fail_if_reprocessed(path):
        raise AssertionError("Repair must not reprocess the PDF.")

    monkeypatch.setattr(ingestion, "ingest_pdf", fail_if_reprocessed)
    repaired = _upload(
        vector_env["service"], vector_env["pdf_path"], vector_env["first_user"]
    )
    repaired_result = repaired["ingestion_results"][0]
    assert repaired_result["success"] is True
    assert repaired_result["repaired"] is True
    assert repaired_result["reused"] is True
    assert repaired_result["indexing_version"] == "v1"
    assert _index_counts(vector_env["engine"], document_id)[
        "document_embeddings"
    ] == row.chunk_count

    # Force a new indexing fingerprint while keeping parser/chunking inputs
    # compatible. Pages and chunks are reused, and the new version is activated
    # only after verification.
    from services import indexing_config

    rebuilt_config = dict(indexing_config.indexing_configuration())
    rebuilt_config["embedding_model_revision"] = "staged-rebuild-test"
    monkeypatch.setattr(
        ingestion, "indexing_fingerprint", lambda: "f" * 64
    )
    monkeypatch.setattr(
        ingestion, "indexing_configuration", lambda: rebuilt_config
    )
    rebuilt = _upload(
        vector_env["service"], vector_env["pdf_path"], vector_env["first_user"]
    )
    rebuilt_result = rebuilt["ingestion_results"][0]
    assert rebuilt_result["success"] is True
    assert rebuilt_result["reused"] is False
    assert rebuilt_result["indexing_version"] == "v2"

    row = _document_row(vector_env["engine"], document_id)
    assert row.indexing_version == "v2"
    assert row.indexing_status == "indexed"
    with vector_env["engine"].connect() as conn:
        versions = conn.execute(
            text(
                "SELECT indexing_version, status FROM index_manifests "
                "WHERE document_id = :document_id ORDER BY indexing_version"
            ),
            {"document_id": document_id},
        ).all()
        chunk_versions = conn.execute(
            text(
                "SELECT indexing_version, count(*) FROM document_chunks "
                "WHERE document_id = :document_id GROUP BY indexing_version"
            ),
            {"document_id": document_id},
        ).all()
        embedding_versions = conn.execute(
            text(
                "SELECT indexing_version, count(*) FROM document_embeddings "
                "WHERE document_id = :document_id GROUP BY indexing_version"
            ),
            {"document_id": document_id},
        ).all()
    assert [(row.indexing_version, row.status) for row in versions] == [
        ("v1", "complete"),
        ("v2", "complete"),
    ]
    assert {row.indexing_version: row[1] for row in chunk_versions} == {
        "v1": row.chunk_count,
        "v2": row.chunk_count,
    }
    assert {row.indexing_version: row[1] for row in embedding_versions} == {
        "v1": row.chunk_count,
        "v2": row.chunk_count,
    }

    active_results = dense_search(
        user_id=vector_env["first_user"],
        document_ids=[str(document_id)],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    )
    assert active_results
    assert all(
        row["metadata"]["indexing_version"] == "v2"
        for row in active_results
    )

    # A failing staged rebuild must leave v2 active and retrievable.
    async def broken_embeddings(**kwargs):
        raise RuntimeError("embedding backend unavailable")

    monkeypatch.setattr(
        ingestion, "indexing_fingerprint", lambda: "g" * 64
    )
    monkeypatch.setattr(ingestion, "_embed_missing", broken_embeddings)
    failed = _upload(
        vector_env["service"], vector_env["pdf_path"], vector_env["first_user"]
    )
    failed_result = failed["ingestion_results"][0]
    assert failed_result["success"] is False

    row = _document_row(vector_env["engine"], document_id)
    assert row.indexing_version == "v2"
    assert row.indexing_status == "indexed"
    assert row.ingestion_status == "completed"
    assert dense_search(
        user_id=vector_env["first_user"],
        document_ids=[str(document_id)],
        query="SN2 polar aprotic solvent DMF",
        k=10,
    )

    with vector_env["engine"].connect() as conn:
        newest_status = conn.execute(
            text(
                "SELECT status FROM index_manifests "
                "WHERE document_id = :document_id "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {"document_id": document_id},
        ).scalar_one()
    assert newest_status != "complete"


def test_cleanup_is_user_scoped_and_retryable(vector_env, monkeypatch):
    first = vector_env["first"]["ingestion_results"][0]
    second = vector_env["second"]["ingestion_results"][0]
    first_document = UUID(first["db_document_id"])
    second_document = UUID(second["db_document_id"])
    second_counts = _index_counts(vector_env["engine"], second_document)
    cleanup = DocumentCleanupService(vector_env["db"])
    first_row = _document_row(vector_env["engine"], first_document)

    async def delete_and_retry():
        scheduled_document, job = await cleanup.schedule_document_deletion(
            document_id=first_document, user_id=vector_env["first_user"]
        )
        assert scheduled_document is not None
        assert scheduled_document.deletion_status == "deletion_pending"
        assert job is not None

        # Soft deletion excludes the document from retrieval immediately.
        assert dense_search(
            user_id=vector_env["first_user"],
            document_ids=[str(first_document)],
            query="SN2 DMF",
            k=10,
        ) == []
        assert dense_search(
            user_id=vector_env["second_user"],
            document_ids=[str(second_document)],
            query="SN2 DMF",
            k=10,
        )

        processed = await cleanup.process_job(job.id)
        assert processed["processed"] is True
        return job

    job = asyncio.run(delete_and_retry())
    assert asyncio.run(cleanup.db_service.get_cleanup_job(job.id)).status == (
        "completed"
    )

    # Index data and the stored file are gone for the deleted user.
    assert _index_counts(vector_env["engine"], first_document) == {
        "document_chunks": 0,
        "document_embeddings": 0,
        "document_pages": 0,
        "index_manifests": 0,
    }
    from services.pdf_inestion_services import resolve_storage_path

    original_path = resolve_storage_path(
        vector_env["first_user"], first_row.object_key
    )
    assert not original_path.exists()

    # The other user's document, chunks, embeddings, and file are untouched.
    assert _index_counts(vector_env["engine"], second_document) == second_counts
    assert _document_row(vector_env["engine"], second_document).deletion_status == (
        "active"
    )
    assert dense_search(
        user_id=vector_env["second_user"],
        document_ids=[str(second_document)],
        query="SN2 DMF",
        k=10,
    )

    # Re-uploading the same checksum after soft deletion is allowed because the
    # unique checksum index is scoped to live rows.
    replacement = _upload(
        vector_env["service"], vector_env["pdf_path"], vector_env["first_user"]
    )
    replacement_document = UUID(
        replacement["ingestion_results"][0]["db_document_id"]
    )
    assert replacement_document != first_document

    original_delete_file = cleanup._delete_file
    attempts: list[int] = []

    async def fail_once(user_id, object_key):
        attempts.append(1)
        raise CleanupError("simulated storage failure")

    monkeypatch.setattr(cleanup, "_delete_file", fail_once)

    async def schedule_and_fail():
        scheduled_document, retry_job = await cleanup.schedule_document_deletion(
            document_id=replacement_document,
            user_id=vector_env["first_user"],
        )
        assert scheduled_document is not None
        failed = await cleanup.process_job(retry_job.id)
        refreshed = await cleanup.db_service.get_cleanup_job(retry_job.id)
        return retry_job, failed, refreshed

    retry_job, failed, refreshed = asyncio.run(schedule_and_fail())
    assert attempts == [1]
    assert failed["processed"] is False
    assert failed["retryable"] is True
    assert refreshed.status == "failed"
    assert refreshed.attempts == 1
    assert refreshed.next_attempt_at is not None
    assert _document_row(
        vector_env["engine"], replacement_document
    ).deletion_status == "cleanup_failed"
    # Relational cleanup is idempotent and already complete before the file
    # failure; the retry only needs to remove the stored file.
    assert _index_counts(vector_env["engine"], replacement_document) == {
        "document_chunks": 0,
        "document_embeddings": 0,
        "document_pages": 0,
        "index_manifests": 0,
    }

    monkeypatch.setattr(cleanup, "_delete_file", original_delete_file)
    completed = asyncio.run(cleanup.process_job(retry_job.id))
    assert completed["processed"] is True
    assert _document_row(
        vector_env["engine"], replacement_document
    ).deletion_status == "deleted"

    with vector_env["engine"].connect() as conn:
        audit_actions = conn.execute(
            text(
                "SELECT action FROM audit_logs "
                "WHERE user_id = :user_id "
                "AND action IN ('document_cleanup_completed')"
            ),
            {"user_id": vector_env["first_user"]},
        ).scalars().all()
    assert len(audit_actions) >= 2


def test_upload_quota_and_storage_quota_are_enforced(
    api_client, registered_user, monkeypatch, tmp_path
):
    from Config.settings import get_settings

    settings = get_settings()
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))

    # Create a documents:write key for quota testing
    write_key = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "doc-write", "scopes": ["documents:write"]},
    )
    assert write_key.status_code == 200, write_key.text
    write_headers = {"X-API-Key": write_key.json()["api_key"]}

    monkeypatch.setattr(settings, "max_documents_per_user", 0)
    response = api_client.post(
        "/documents/upload",
        headers={**write_headers, "X-Forwarded-For": "203.0.113.10"},
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )
    assert response.status_code == 429
    assert not list(tmp_path.rglob("*.pdf"))

    monkeypatch.setattr(settings, "max_documents_per_user", 500)
    monkeypatch.setattr(settings, "max_user_storage_bytes", 1)
    response = api_client.post(
        "/documents/upload",
        headers={**write_headers, "X-Forwarded-For": "203.0.113.11"},
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )
    assert response.status_code == 413
    assert not list(tmp_path.rglob("*.pdf"))


def test_upload_rate_limit_returns_429(
    api_client, registered_user, monkeypatch, tmp_path
):
    import api.document_routes as document_routes
    from Config.settings import get_settings

    # Create a documents:write key for rate limit testing
    write_key = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "doc-rate-limit", "scopes": ["documents:write"]},
    )
    assert write_key.status_code == 200, write_key.text
    write_headers = {"X-API-Key": write_key.json()["api_key"]}

    def fake_pdf_upload(state, user_id=None, service=None):
        return {
            "pdf_ingested": True,
            "ingestion_results": [
                {
                    "success": True,
                    "document_id": "rate-limit-checksum",
                    "db_document_id": str(uuid4()),
                    "chunks_created": 1,
                }
            ],
        }

    settings = get_settings()
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(settings, "upload_rate_limit_per_minute", 1)
    monkeypatch.setattr(document_routes, "pdf_upload", fake_pdf_upload)

    # Use a dedicated client identity so the sliding window is isolated from
    # other upload tests sharing the TestClient transport.
    rate_limit_headers = {
        **write_headers,
        "X-Forwarded-For": "198.51.100.77",
    }

    first = api_client.post(
        "/documents/upload",
        headers=rate_limit_headers,
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )
    second = api_client.post(
        "/documents/upload",
        headers=rate_limit_headers,
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 429
    # Allow for the one-second wall-clock tick between the two requests.
    retry_after = int(second.headers["retry-after"])
    assert 1 <= retry_after <= 60
    assert "rate limit" in second.text.lower()


def test_legacy_pdf_context_is_disabled_by_default(
    api_client, registered_user, monkeypatch
):
    from Config.settings import get_settings

    monkeypatch.setattr(get_settings(), "allow_legacy_pdf_context", False)

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "pdf_context": ["test_literature.pdf"],
        },
    )

    assert response.status_code == 403
    body = response.json()
    assert "error" in body
    assert "disabled" in body["error"]["message"].lower()
