"""Tests for the safe PDF upload endpoint."""

from __future__ import annotations

from pathlib import Path

import pytest


PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def _fake_ingestion(recorded: list[Path]):
    def fake_pdf_upload(state, user_id=None, service=None):
        path = Path(state["uploaded_docs"][0])
        assert path.is_file()
        recorded.append(path)
        return {
            "pdf_ingested": True,
            "external_doc_available": True,
            "document_ids": ["checksum-123"],
            "ingestion_results": [
                {
                    "path": str(path),
                    "success": True,
                    "document_id": "checksum-123",
                    "db_document_id": "00000000-0000-0000-0000-000000000001",
                    "pdf_name": path.name,
                    "total_pages": 2,
                    "chunks_created": 3,
                }
            ],
            "warnings": [],
        }

    return fake_pdf_upload


def _write_headers(api_client, user: dict, name: str = "doc-writer") -> dict:
    created = api_client.post(
        "/auth/api-keys",
        headers=user["headers"],
        json={"name": name, "scopes": ["documents:write"]},
    )
    assert created.status_code == 200, created.text
    return {"X-API-Key": created.json()["api_key"]}


def test_upload_pdf_stores_file_and_returns_references(
    api_client, registered_user, monkeypatch, tmp_path
):
    import api.document_routes as document_routes

    recorded: list[Path] = []
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(
        document_routes, "pdf_upload", _fake_ingestion(recorded)
    )

    response = api_client.post(
        "/documents/upload",
        headers=_write_headers(api_client, registered_user),
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["document_id"] == "checksum-123"
    assert body["db_document_id"] == (
        "00000000-0000-0000-0000-000000000001"
    )
    assert body["filename"] == "paper.pdf"
    assert body["size_bytes"] == len(PDF_BYTES)
    assert body["total_pages"] == 2
    assert body["chunks_created"] == 3
    assert len(recorded) == 1
    assert recorded[0].is_file()
    assert recorded[0].suffix == ".pdf"
    assert recorded[0].name != "paper.pdf"


def test_reused_upload_removes_the_new_temporary_copy(
    api_client, registered_user, monkeypatch, tmp_path
):
    import api.document_routes as document_routes

    recorded: list[Path] = []

    def fake_reused_upload(state, user_id=None, service=None):
        path = Path(state["uploaded_docs"][0])
        assert path.is_file()
        recorded.append(path)
        return {
            "pdf_ingested": True,
            "external_doc_available": True,
            "document_ids": ["checksum-123"],
            "ingestion_results": [
                {
                    "path": str(path),
                    "success": True,
                    "document_id": "checksum-123",
                    "db_document_id": "00000000-0000-0000-0000-000000000001",
                    "pdf_name": "paper.pdf",
                    "total_pages": 2,
                    "chunks_created": 3,
                    "reused": True,
                }
            ],
            "warnings": [],
        }

    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(
        document_routes, "pdf_upload", fake_reused_upload
    )

    response = api_client.post(
        "/documents/upload",
        headers=_write_headers(api_client, registered_user),
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )

    assert response.status_code == 201, response.text
    assert response.json()["document_id"] == "checksum-123"
    assert recorded and not recorded[0].exists()
    assert not list(tmp_path.rglob("*.pdf"))


def test_upload_rejects_non_pdf_content_type(
    api_client, registered_user, monkeypatch, tmp_path
):
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))

    response = api_client.post(
        "/documents/upload",
        headers=_write_headers(api_client, registered_user),
        files={"file": ("paper.pdf", PDF_BYTES, "text/plain")},
    )

    assert response.status_code == 415


def test_upload_rejects_invalid_pdf_signature(
    api_client, registered_user, monkeypatch, tmp_path
):
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))

    response = api_client.post(
        "/documents/upload",
        headers=_write_headers(api_client, registered_user),
        files={"file": ("paper.pdf", b"not a pdf", "application/pdf")},
    )

    assert response.status_code == 415
    assert not list(tmp_path.rglob("*.part"))


def test_upload_rejects_oversized_pdf(
    api_client, registered_user, monkeypatch, tmp_path
):
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("MAX_PDF_UPLOAD_BYTES", "8")

    response = api_client.post(
        "/documents/upload",
        headers=_write_headers(api_client, registered_user),
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )

    assert response.status_code == 413
    assert not list(tmp_path.rglob("*.pdf"))


def test_upload_requires_documents_write_scope(
    api_client, registered_user, monkeypatch, tmp_path
):
    monkeypatch.setenv("CHEMSTUDIO_UPLOAD_DIRECTORY", str(tmp_path))
    created = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "predict-only", "scopes": ["predict"]},
    )

    response = api_client.post(
        "/documents/upload",
        headers={"X-API-Key": created.json()["api_key"]},
        files={"file": ("paper.pdf", PDF_BYTES, "application/pdf")},
    )

    assert response.status_code == 403
