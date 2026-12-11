r"""Full live end-to-end checks for the running Chem Process Studio API.

This runner targets a real API process, the real PostgreSQL database, real PDF
ingestion/retrieval, and the configured reaction model. It covers authentication,
logout key isolation, CORS, document upload, document-ID predictions, legacy path
rejection, confidence handling, persistence, and user isolation.

Usage (PowerShell):
    .\.venv\Scripts\python.exe scripts\run_e2e_full.py --cleanup
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

import requests
from sqlalchemy import create_engine, text


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Config.settings import get_settings


OUTPUT = ROOT / "test-results"
PDF_FIXTURE = ROOT / "test_literature.pdf"
JSON_REPORT = OUTPUT / "e2e-full-report.json"
MARKDOWN_REPORT = OUTPUT / "e2e-full-report.md"
PASSWORD = "SecurePass123!"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


@dataclass
class Check:
    name: str
    status: str
    detail: str
    duration_seconds: float


class FullE2E:
    def __init__(
        self,
        base_url: str,
        db_url: str,
        timeout: float,
        cleanup: bool,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.cleanup = cleanup
        self.session = requests.Session()
        self.engine = create_engine(db_url, pool_pre_ping=True)
        self.checks: list[Check] = []
        self.user_ids: list[str] = []
        self.email = ""
        self.user_id = ""
        self.api_key = ""
        self.second_key = ""
        self.second_user_id = ""
        self.document_id = ""
        self.document_checksum = ""
        self.document_chunks = 0
        self.second_document_id = ""
        self.plain_body: dict[str, Any] = {}
        self.document_body: dict[str, Any] = {}

    def _record(
        self,
        name: str,
        status: str,
        detail: str,
        duration_seconds: float,
    ) -> None:
        self.checks.append(
            Check(
                name=name,
                status=status,
                detail=detail,
                duration_seconds=round(duration_seconds, 3),
            )
        )
        print(
            f"{status:4} {name:<37} {duration_seconds:7.2f}s  {detail}",
            flush=True,
        )

    def check(
        self,
        name: str,
        callback: Callable[[], str],
        severity: str = "fail",
    ) -> bool:
        started = time.perf_counter()
        try:
            detail = callback()
            status = "PASS"
        except Exception as error:
            status = "WARN" if severity == "warn" else "FAIL"
            detail = f"{type(error).__name__}: {error}"
        self._record(
            name,
            status,
            detail,
            time.perf_counter() - started,
        )
        return status != "FAIL"

    def _request(
        self,
        method: str,
        path: str,
        expected: int | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        url = (
            path
            if path.startswith(("http://", "https://"))
            else f"{self.base_url}{path}"
        )
        response = self.session.request(
            method,
            url,
            timeout=self.timeout,
            **kwargs,
        )
        if expected is not None and response.status_code != expected:
            raise AssertionError(
                f"{method} {path} returned {response.status_code}: "
                f"{response.text[:500]}"
            )
        return response

    def _json(self, response: requests.Response) -> dict[str, Any]:
        try:
            return response.json()
        except ValueError as error:
            raise AssertionError(
                f"Expected JSON from {response.url}: {response.text[:500]}"
            ) from error

    def _headers(self, key: str | None = None) -> dict[str, str]:
        return {"X-API-Key": key or self.api_key}

    def _predict(
        self,
        reactants: str,
        mechanism: str,
        conditions: dict[str, Any] | None = None,
        document_ids: list[str] | None = None,
        pdf_context: list[str] | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reactants": reactants,
            "mechanism": mechanism,
            "conditions": conditions or {},
        }
        if document_ids is not None:
            payload["document_ids"] = document_ids
        if pdf_context is not None:
            payload["pdf_context"] = pdf_context
        response = self._request(
            "POST",
            "/predict",
            expected=200,
            headers=self._headers(key),
            json=payload,
        )
        return self._json(response)

    def _assert_prediction_contract(self, body: dict[str, Any]) -> None:
        assert isinstance(body.get("success"), bool), body
        assert "prediction" in body, body
        assert "confidence" in body, body
        assert "verification" in body, body
        assert "metadata" in body, body
        confidence = body.get("confidence")
        assert confidence is None or (
            isinstance(confidence, (int, float))
            and 0.0 <= float(confidence) <= 1.0
        ), body

    def _fetchone(
        self,
        sql: str,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            row = connection.execute(text(sql), params).mappings().first()
            return dict(row) if row is not None else None

    def health(self) -> str:
        body = self._json(self._request("GET", "/health", expected=200))
        assert body.get("api") == "available", body
        assert body.get("database") == "available", body
        model = body.get("model") or {}
        assert model.get("configured") is True, body
        assert model.get("available") is True, body
        return f"status={body.get('status')} model=True"

    def liveness(self) -> str:
        body = self._json(self._request("GET", "/health/live", expected=200))
        assert body == {"status": "ok", "api": "available"}, body
        return "api-only liveness is 200"

    def register(self) -> str:
        self.email = f"e2e_full_{uuid4().hex[:12]}@example.com"
        body = self._json(
            self._request(
                "POST",
                "/auth/register",
                expected=201,
                json={"email": self.email, "password": PASSWORD},
            )
        )
        self.user_id = body["user"]["id"]
        self.api_key = body["api_key"]["api_key"]
        self.user_ids.append(self.user_id)
        return f"user_id={self.user_id}"

    def password_hash(self) -> str:
        row = self._fetchone(
            "SELECT hashed_password FROM users WHERE id = :user_id",
            {"user_id": UUID(self.user_id)},
        )
        assert row is not None, "user not found"
        stored = row["hashed_password"]
        assert stored.startswith("$argon2id$"), stored[:20]
        assert PASSWORD not in stored, "plaintext password stored"
        return f"argon2id hash length={len(stored)}"

    def duplicate_register(self) -> str:
        response = self._request(
            "POST",
            "/auth/register",
            expected=409,
            json={"email": self.email, "password": PASSWORD},
        )
        return f"duplicate rejected ({response.status_code})"

    def login(self) -> str:
        body = self._json(
            self._request(
                "POST",
                "/auth/login",
                expected=200,
                json={"email": self.email, "password": PASSWORD},
            )
        )
        login_key = body["api_key"]["api_key"]
        me = self._json(
            self._request(
                "GET",
                "/auth/me",
                expected=200,
                headers=self._headers(login_key),
            )
        )
        assert me["email"] == self.email, me
        return f"login key works for {me['email']}"

    def bad_password(self) -> str:
        response = self._request(
            "POST",
            "/auth/login",
            expected=401,
            json={"email": self.email, "password": "wrong-password"},
        )
        return f"wrong password rejected ({response.status_code})"

    def missing_and_invalid_keys(self) -> str:
        self._request(
            "POST",
            "/predict",
            expected=401,
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )
        self._request(
            "POST",
            "/predict",
            expected=401,
            headers={"X-API-Key": "invalid-key"},
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )
        return "missing and invalid keys rejected (401)"

    def cors_allowed(self) -> str:
        origin = os.getenv(
            "CORS_ORIGINS",
            get_settings().cors_origins,
        ).split(",")[0].strip()
        response = self._request(
            "OPTIONS",
            "/predict",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-API-Key,Content-Type",
            },
        )
        assert response.status_code == 200, response.status_code
        assert response.headers.get("access-control-allow-origin") == origin
        allowed_headers = response.headers.get(
            "access-control-allow-headers", ""
        ).lower()
        assert "x-api-key" in allowed_headers, allowed_headers
        return f"origin={origin}"

    def cors_rejected(self) -> str:
        response = self._request(
            "OPTIONS",
            "/predict",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert response.status_code == 400, response.status_code
        assert "access-control-allow-origin" not in response.headers
        return "unconfigured origin rejected (400)"

    def upload_valid(self) -> str:
        with PDF_FIXTURE.open("rb") as handle:
            response = self._request(
                "POST",
                "/documents/upload",
                expected=201,
                headers=self._headers(),
                files={
                    "file": (
                        PDF_FIXTURE.name,
                        handle,
                        "application/pdf",
                    )
                },
            )
        body = self._json(response)
        required = {
            "document_id",
            "db_document_id",
            "filename",
            "size_bytes",
            "total_pages",
            "chunks_created",
            "status",
        }
        assert required <= set(body), body
        assert body["status"] == "completed", body
        assert body["db_document_id"], body
        assert body["document_id"], body
        assert body["size_bytes"] == PDF_FIXTURE.stat().st_size, body
        assert (body["total_pages"] or 0) >= 1, body
        assert (body["chunks_created"] or 0) >= 1, body
        self.document_id = body["db_document_id"]
        self.document_checksum = body["document_id"]
        self.document_chunks = body["chunks_created"]
        return (
            f"document={self.document_id}; "
            f"checksum={self.document_checksum[:12]}...; "
            f"pages={body['total_pages']}; chunks={body['chunks_created']}"
        )

    def upload_duplicate(self) -> str:
        with PDF_FIXTURE.open("rb") as handle:
            response = self._request(
                "POST",
                "/documents/upload",
                expected=201,
                headers=self._headers(),
                files={
                    "file": (
                        PDF_FIXTURE.name,
                        handle,
                        "application/pdf",
                    )
                },
            )
        body = self._json(response)
        assert body["document_id"] == self.document_checksum, body
        assert body["db_document_id"] == self.document_id, body
        assert body["chunks_created"] == self.document_chunks, body
        return (
            f"reused document={self.document_id}; "
            f"chunks={body['chunks_created']}"
        )

    def upload_bad_type(self) -> str:
        response = self._request(
            "POST",
            "/documents/upload",
            expected=415,
            headers=self._headers(),
            files={"file": ("paper.pdf", b"%PDF-1.4\n", "text/plain")},
        )
        return f"non-PDF content type rejected ({response.status_code})"

    def upload_bad_signature(self) -> str:
        response = self._request(
            "POST",
            "/documents/upload",
            expected=415,
            headers=self._headers(),
            files={
                "file": (
                    "paper.pdf",
                    b"not a pdf",
                    "application/pdf",
                )
            },
        )
        return f"invalid PDF signature rejected ({response.status_code})"

    def upload_oversized(self) -> str:
        oversized = b"%PDF-1.4\n" + b"0" * (MAX_UPLOAD_BYTES + 1)
        response = self._request(
            "POST",
            "/documents/upload",
            expected=413,
            headers=self._headers(),
            files={
                "file": (
                    "oversized.pdf",
                    oversized,
                    "application/pdf",
                )
            },
        )
        return f"oversized PDF rejected ({response.status_code})"

    def upload_requires_auth_and_scope(self) -> str:
        self._request(
            "POST",
            "/documents/upload",
            expected=401,
            files={"file": ("paper.pdf", b"%PDF-1.4\n", "application/pdf")},
        )
        predict_only = self._json(
            self._request(
                "POST",
                "/auth/api-keys",
                expected=200,
                headers=self._headers(),
                json={"name": "e2e-full-predict-only", "scopes": ["predict"]},
            )
        )
        self._request(
            "POST",
            "/documents/upload",
            expected=403,
            headers=self._headers(predict_only["api_key"]),
            files={"file": ("paper.pdf", b"%PDF-1.4\n", "application/pdf")},
        )
        return "missing key=401; predict-only key=403"

    def predict_with_document_id(self) -> str:
        self.document_body = self._predict(
            "CCBr.[Na+].[C-]#N",
            "SN2",
            conditions={"solvent": "DMF"},
            document_ids=[self.document_id],
        )
        self._assert_prediction_contract(self.document_body)
        metadata = self.document_body["metadata"]
        assert metadata["document_ids"] == [self.document_checksum], metadata
        results = metadata.get("ingestion_results") or []
        assert results and results[0].get("reused") is True, results
        assert results[0].get("db_document_id") == self.document_id, results
        contexts = metadata.get("retrieved_context") or []
        assert contexts, metadata
        assert len(contexts) == self.document_chunks, (
            f"retrieval returned {len(contexts)} chunks for "
            f"{self.document_chunks} stored chunks"
        )
        joined = " ".join(str(item.get("content", "")) for item in contexts)
        assert "SN2" in joined or "DMF" in joined, joined[:500]
        return (
            f"success={self.document_body['success']}; "
            f"chunks={len(contexts)}; confidence="
            f"{self.document_body['confidence']}"
        )

    def documents_require_read_scope(self) -> str:
        predict_only = self._json(
            self._request(
                "POST",
                "/auth/api-keys",
                expected=200,
                headers=self._headers(),
                json={"name": "e2e-full-no-doc-read", "scopes": ["predict"]},
            )
        )
        response = self._request(
            "POST",
            "/predict",
            expected=403,
            headers=self._headers(predict_only["api_key"]),
            json={
                "reactants": "CCO",
                "mechanism": "Oxidation",
                "document_ids": [self.document_id],
            },
        )
        assert "documents:read" in response.json()["detail"]
        return "predict key without documents:read rejected (403)"

    def second_user_isolation(self) -> str:
        second_email = f"e2e_full_second_{uuid4().hex[:10]}@example.com"
        registered = self._json(
            self._request(
                "POST",
                "/auth/register",
                expected=201,
                json={"email": second_email, "password": PASSWORD},
            )
        )
        self.second_user_id = registered["user"]["id"]
        self.user_ids.append(self.second_user_id)
        second_key = registered["api_key"]["api_key"]

        with PDF_FIXTURE.open("rb") as handle:
            upload = self._json(
                self._request(
                    "POST",
                    "/documents/upload",
                    expected=201,
                    headers=self._headers(second_key),
                    files={
                        "file": (
                            PDF_FIXTURE.name,
                            handle,
                            "application/pdf",
                        )
                    },
                )
            )
        self.second_document_id = upload["db_document_id"]
        assert self.second_document_id != self.document_id, upload

        cross_user = self._request(
            "POST",
            "/predict",
            expected=404,
            headers=self._headers(second_key),
            json={
                "reactants": "CCO",
                "mechanism": "Oxidation",
                "document_ids": [self.document_id],
            },
        )
        assert "Document not found" in cross_user.json()["detail"]

        own = self._predict(
            "CCBr.[Na+].[C-]#N",
            "SN2",
            conditions={"solvent": "DMF"},
            document_ids=[self.second_document_id],
            key=second_key,
        )
        self._assert_prediction_contract(own)
        assert own["metadata"]["document_ids"] == [upload["document_id"]]
        return (
            f"second_user={self.second_user_id}; "
            f"document={self.second_document_id}; cross-user=404"
        )

    def plain_prediction_and_confidence(self) -> str:
        self.plain_body = self._predict("CCO", "Oxidation")
        self._assert_prediction_contract(self.plain_body)
        direct = self._json(
            self._request(
                "POST",
                f"{self.model_url}/predict",
                expected=200,
                json={"reactants": "CCO", "mechanism": "Oxidation"},
            )
        )
        model_confidence = direct.get("confidence")
        if model_confidence is None:
            assert self.plain_body["confidence"] is None, self.plain_body
        else:
            assert isinstance(self.plain_body["confidence"], (int, float))
        return (
            f"success={self.plain_body['success']}; "
            f"prediction={self.plain_body['prediction']}; "
            f"confidence={self.plain_body['confidence']}"
        )

    def invalid_smiles(self) -> str:
        body = self._predict("not a smiles", "SN2")
        self._assert_prediction_contract(body)
        assert body["success"] is False, body
        assert body["prediction"] is None, body
        assert body["warnings"], body
        return f"success=False; warnings={len(body['warnings'])}"

    def legacy_path_rejection(self) -> str:
        with tempfile.TemporaryDirectory() as directory:
            outside_pdf = Path(directory) / "outside.pdf"
            outside_pdf.write_bytes(b"%PDF-1.4\n")
            response = self._request(
                "POST",
                "/predict",
                expected=400,
                headers=self._headers(),
                json={
                    "reactants": "CCO",
                    "mechanism": "Oxidation",
                    "pdf_context": [str(outside_pdf)],
                },
            )
            assert "PDF_CONTEXT_ALLOWED_ROOTS" in response.json()["detail"]

        response = self._request(
            "POST",
            "/predict",
            expected=400,
            headers=self._headers(),
            json={
                "reactants": "CCO",
                "mechanism": "Oxidation",
                "pdf_context": ["notes.txt"],
            },
        )
        assert "must be PDF files" in response.json()["detail"]
        return "outside path and non-PDF rejected (400)"

    def logout_preserves_other_keys(self) -> str:
        created = self._json(
            self._request(
                "POST",
                "/auth/api-keys",
                expected=200,
                headers=self._headers(),
                json={
                    "name": "e2e-full-second-session",
                    "scopes": ["predict", "documents:read"],
                },
            )
        )
        self.second_key = created["api_key"]
        self._request(
            "POST",
            "/auth/logout",
            expected=200,
            headers=self._headers(),
        )
        self._request(
            "GET",
            "/auth/me",
            expected=403,
            headers=self._headers(),
        )
        me = self._json(
            self._request(
                "GET",
                "/auth/me",
                expected=200,
                headers=self._headers(self.second_key),
            )
        )
        assert me["email"] == self.email, me
        return "current key revoked; second key still valid"

    def persistence(self) -> str:
        run = self._fetchone(
            """
            SELECT wr.id, wr.status
            FROM workflow_runs wr
            WHERE wr.user_id = :user_id AND wr.smiles = 'CCO'
            ORDER BY wr.created_at DESC
            LIMIT 1
            """,
            {"user_id": UUID(self.user_id)},
        )
        assert run is not None, "workflow run not found"
        assert run["status"] == "completed", run

        document = self._fetchone(
            """
            SELECT id, ingestion_status, chunk_count
            FROM documents
            WHERE id = :document_id AND user_id = :user_id
            """,
            {
                "document_id": UUID(self.document_id),
                "user_id": UUID(self.user_id),
            },
        )
        assert document is not None, "document not found"
        assert document["ingestion_status"] == "completed", document
        assert document["chunk_count"] > 0, document

        confidence = self._fetchone(
            """
            SELECT p.confidence
            FROM predictions p
            JOIN workflow_runs r ON r.id = p.workflow_run_id
            WHERE r.user_id = :user_id
            ORDER BY p.created_at DESC
            LIMIT 1
            """,
            {"user_id": UUID(self.user_id)},
        )
        return (
            f"run={run['id']}; document={document['id']}; "
            f"latest_confidence={None if confidence is None else confidence['confidence']}"
        )

    def cleanup_data(self) -> str:
        if not self.cleanup:
            return "skipped (use --cleanup)"
        try:
            upload_root = Path(
                os.getenv(
                    "CHEMSTUDIO_UPLOAD_DIRECTORY",
                    get_settings().upload_directory,
                )
            )
            if not upload_root.is_absolute():
                upload_root = ROOT / upload_root

            with self.engine.begin() as connection:
                for user_id in self.user_ids:
                    params = {"user_id": UUID(user_id)}
                    connection.execute(
                        text(
                            "DELETE FROM audit_logs "
                            "WHERE user_id = :user_id"
                        ),
                        params,
                    )
                    connection.execute(
                        text(
                            "DELETE FROM workflow_runs "
                            "WHERE user_id = :user_id"
                        ),
                        params,
                    )
                    connection.execute(
                        text("DELETE FROM users WHERE id = :user_id"),
                        params,
                    )
                    shutil.rmtree(
                        upload_root / str(user_id), ignore_errors=True
                    )
        except Exception as error:
            self._record(
                "db.cleanup",
                "WARN",
                f"{type(error).__name__}: {error}",
                0.0,
            )
            return "cleanup failed; see warning"
        return (
            f"removed {len(self.user_ids)} test users, their runs, "
            "and uploads"
        )

    def run(self) -> int:
        self.model_url = os.getenv("MODEL_ENDPOINT", "").rstrip("/")
        if not self.model_url:
            settings = get_settings()
            self.model_url = (settings.model_endpoint or "").rstrip("/")

        if not self.check("api.health", self.health):
            return self.finalize()
        self.check("api.liveness", self.liveness)
        if not self.check("auth.register", self.register):
            return self.finalize()

        self.check("auth.password_hash", self.password_hash)
        self.check("auth.duplicate_register", self.duplicate_register)
        self.check("auth.login", self.login)
        self.check("auth.bad_password", self.bad_password)
        self.check("auth.missing_and_invalid_keys", self.missing_and_invalid_keys)
        self.check("cors.allowed_preflight", self.cors_allowed)
        self.check("cors.rejected_origin", self.cors_rejected)

        if not self.check("documents.upload", self.upload_valid):
            return self.finalize()
        self.check("documents.duplicate_upload", self.upload_duplicate)
        self.check("documents.bad_content_type", self.upload_bad_type)
        self.check("documents.bad_signature", self.upload_bad_signature)
        self.check("documents.oversized", self.upload_oversized)
        self.check("documents.auth_and_scope", self.upload_requires_auth_and_scope)
        if not self.check(
            "prediction.document_id", self.predict_with_document_id
        ):
            return self.finalize()
        self.check(
            "documents.read_scope",
            self.documents_require_read_scope,
        )
        self.check(
            "documents.user_isolation",
            self.second_user_isolation,
        )

        self.check("prediction.plain_contract", self.plain_prediction_and_confidence)
        self.check(
            "prediction.plain_chemistry",
            self.plain_chemistry,
            severity="warn",
        )
        self.check("validation.invalid_smiles", self.invalid_smiles)
        self.check("legacy.path_rejection", self.legacy_path_rejection)
        self.check("auth.logout_key_isolation", self.logout_preserves_other_keys)
        self.check("db.persistence", self.persistence)
        self.check("db.cleanup", self.cleanup_data)
        return self.finalize()

    def plain_chemistry(self) -> str:
        if self.plain_body.get("success") is True:
            return f"model product accepted: {self.plain_body['prediction']}"
        warnings = self.plain_body.get("warnings") or []
        return (
            f"model product rejected by chemistry validation; "
            f"warnings={len(warnings)}"
        )

    def finalize(self) -> int:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        summary = {
            "passed": sum(check.status == "PASS" for check in self.checks),
            "failed": sum(check.status == "FAIL" for check in self.checks),
            "warned": sum(check.status == "WARN" for check in self.checks),
            "total": len(self.checks),
        }
        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "mode": (
                "live HTTP API, PostgreSQL, real PDF upload/ingestion, "
                "retrieval, and configured reaction model"
            ),
            "base_url": self.base_url,
            "model_url": self.model_url,
            "pdf_fixture": str(PDF_FIXTURE),
            "summary": summary,
            "checks": [asdict(check) for check in self.checks],
        }
        JSON_REPORT.write_text(
            json.dumps(report, indent=2),
            encoding="utf-8",
        )
        rows = "\n".join(
            "| {status} | `{name}` | {detail} | {duration:.2f}s |".format(
                status=check.status,
                name=check.name,
                detail=check.detail.replace("|", "\\|").replace(
                    "\n", " "
                ),
                duration=check.duration_seconds,
            )
            for check in self.checks
        )
        markdown = f"""# Chem Process Studio Full Live E2E Report

Generated: {report['generated_at']}

## Result

- Total: {summary['total']}
- Passed: {summary['passed']}
- Failed: {summary['failed']}
- Warnings: {summary['warned']}
- API: {self.base_url}
- Model: {self.model_url}

## Checks

| Result | Check | Detail | Duration |
| --- | --- | --- | --- |
{rows}
"""
        MARKDOWN_REPORT.write_text(markdown, encoding="utf-8")
        print()
        print(
            "Summary: "
            f"{summary['passed']} passed, "
            f"{summary['failed']} failed, "
            f"{summary['warned']} warnings"
        )
        print(f"Report: {MARKDOWN_REPORT}")
        print(f"Machine-readable report: {JSON_REPORT}")
        return 0 if summary["failed"] == 0 else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run full live E2E checks against the running API."
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="API base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--db-url",
        default=get_settings().database_url,
        help="PostgreSQL SQLAlchemy URL (default: configured database_url)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Per-request timeout in seconds (default: 300)",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete users and workflow runs created by this run.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    return FullE2E(
        base_url=args.base_url,
        db_url=args.db_url,
        timeout=args.timeout,
        cleanup=args.cleanup,
    ).run()


if __name__ == "__main__":
    raise SystemExit(main())
