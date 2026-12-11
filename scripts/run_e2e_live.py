r"""Run live end-to-end checks against a running Chem Process Studio API.

The script exercises the real HTTP API, PostgreSQL, PDF ingestion, Chroma/BM25
retrieval, the configured reaction model, and the configured LLM verifier.
Exact remote-model chemistry is reported as WARN rather than FAIL; API
contracts, authentication, citations, persistence, and user isolation are
hard failures.

Usage (PowerShell):
    .\.venv\Scripts\python.exe scripts\run_e2e_live.py
    .\.venv\Scripts\python.exe scripts\run_e2e_live.py --cleanup
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable
from uuid import UUID, uuid4

import requests
from rdkit import Chem
from sqlalchemy import create_engine, text


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Config.settings import get_settings


OUTPUT = ROOT / "test-results"
PDF_FIXTURE = ROOT / "test_literature.pdf"
JSON_REPORT = OUTPUT / "e2e-live-report.json"
MARKDOWN_REPORT = OUTPUT / "e2e-live-report.md"

PASSWORD = "SecurePass123!"
EXPECTED_PCC_PRODUCT = "CC=O"
EXPECTED_SN2_PRODUCT = "CCC#N"
SN2_REACTANTS = "CCBr.[Na+].[C-]#N"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    duration_seconds: float


def canonical_smiles(smiles: str) -> str:
    mol = Chem.MolFromSmiles(smiles)
    return Chem.MolToSmiles(mol) if mol is not None else smiles


class LiveE2E:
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
        self.plain_body: dict[str, Any] = {}
        self.pcc_body: dict[str, Any] = {}
        self.sn2_body: dict[str, Any] = {}
        self.pdf_body: dict[str, Any] = {}
        self.pdf_checksum = ""
        self.pdf_document_id = ""
        self.second_user_id = ""
        self.second_user_email = ""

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
            f"{status:4} {name:<34} {duration_seconds:7.2f}s  {detail}",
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
        response = self.session.request(
            method,
            f"{self.base_url}{path}",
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
        pdf_context: list[str] | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reactants": reactants,
            "mechanism": mechanism,
            "conditions": conditions or {},
        }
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
        assert "verification" in body, body
        assert "metadata" in body, body
        confidence = body.get("confidence")
        assert confidence is None or (
            isinstance(confidence, (int, float))
            and 0.0 <= float(confidence) <= 1.0
        ), body
        if body["success"]:
            assert body["prediction"], body
            return
        assert body["warnings"], body
        results = (body.get("verification") or {}).get("results") or {}
        assert results.get("product_validation") is False, body

    def _fetchone(
        self,
        sql: str,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            row = connection.execute(text(sql), params).mappings().first()
            return dict(row) if row is not None else None

    def _fetchall(
        self,
        sql: str,
        params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = connection.execute(text(sql), params).mappings().all()
            return [dict(row) for row in rows]

    def health(self) -> str:
        body = self._json(self._request("GET", "/health", expected=200))
        assert body.get("api") == "available", body
        assert body.get("database") == "available", body
        model = body.get("model") or {}
        return (
            f"status={body.get('status')} "
            f"model={model.get('available')}"
        )

    def register(self) -> str:
        self.email = f"e2e_live_{uuid4().hex[:12]}@example.com"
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

    def duplicate_registration(self) -> str:
        response = self._request(
            "POST",
            "/auth/register",
            expected=409,
            json={"email": self.email, "password": PASSWORD},
        )
        return f"duplicate rejected ({response.status_code})"

    def login_and_me(self) -> str:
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
        return f"login key works; email={me['email']}"

    def me(self) -> str:
        body = self._json(
            self._request(
                "GET",
                "/auth/me",
                expected=200,
                headers=self._headers(),
            )
        )
        assert body["email"] == self.email, body
        return f"user={body['id']}"

    def missing_key(self) -> str:
        response = self._request(
            "POST",
            "/predict",
            expected=401,
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )
        return f"missing key rejected ({response.status_code})"

    def invalid_key(self) -> str:
        response = self._request(
            "POST",
            "/predict",
            expected=401,
            headers={"X-API-Key": "invalid-key"},
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )
        return f"invalid key rejected ({response.status_code})"

    def missing_scope(self) -> str:
        created = self._json(
            self._request(
                "POST",
                "/auth/api-keys",
                expected=200,
                headers=self._headers(),
                json={"name": "e2e-validate-only", "scopes": ["validate"]},
            )
        )
        response = self._request(
            "POST",
            "/predict",
            expected=403,
            headers=self._headers(created["api_key"]),
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )
        return f"validate-only key rejected ({response.status_code})"

    def revoked_key(self) -> str:
        created = self._json(
            self._request(
                "POST",
                "/auth/api-keys",
                expected=200,
                headers=self._headers(),
                json={"name": "e2e-revoke-me", "scopes": ["predict"]},
            )
        )
        self._request(
            "DELETE",
            f"/auth/api-keys/{created['key_prefix']}",
            expected=200,
            headers=self._headers(),
        )
        response = self._request(
            "POST",
            "/predict",
            expected=403,
            headers=self._headers(created["api_key"]),
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )
        return f"revoked key rejected ({response.status_code})"

    def invalid_smiles(self) -> str:
        body = self._predict("not a smiles", "SN2")
        assert body["success"] is False, body
        assert body["warnings"], body
        return f"success=False; warnings={len(body['warnings'])}"

    def plain_prediction(self) -> str:
        self.plain_body = self._predict("CCO", "Oxidation")
        self._assert_prediction_contract(self.plain_body)
        return (
            f"success={self.plain_body['success']}; "
            f"prediction={self.plain_body['prediction']}"
        )

    def plain_success(self) -> str:
        assert self.plain_body["success"] is True, (
            f"model output was rejected; warnings="
            f"{self.plain_body['warnings']}"
        )
        return f"prediction={self.plain_body['prediction']}"

    def pcc_prediction(self) -> str:
        self.pcc_body = self._predict(
            "CCO",
            "Oxidation",
            conditions={"reagents": "PCC", "solvent": "DCM"},
        )
        self._assert_prediction_contract(self.pcc_body)
        return (
            f"success={self.pcc_body['success']}; "
            f"prediction={self.pcc_body['prediction']}"
        )

    def pcc_success(self) -> str:
        assert self.pcc_body["success"] is True, (
            f"model output was rejected; warnings="
            f"{self.pcc_body['warnings']}"
        )
        return f"prediction={self.pcc_body['prediction']}"

    def pcc_product(self) -> str:
        product = canonical_smiles(self.pcc_body["prediction"])
        expected = canonical_smiles(EXPECTED_PCC_PRODUCT)
        assert product == expected, f"expected {expected}, got {product}"
        return f"canonical product={product}"

    def sn2_prediction(self) -> str:
        self.sn2_body = self._predict(
            SN2_REACTANTS,
            "SN2",
            conditions={"solvent": "DMF"},
        )
        self._assert_prediction_contract(self.sn2_body)
        return (
            f"success={self.sn2_body['success']}; "
            f"prediction={self.sn2_body['prediction']}"
        )

    def sn2_success(self) -> str:
        assert self.sn2_body["success"] is True, (
            f"model output was rejected; warnings="
            f"{self.sn2_body['warnings']}"
        )
        return f"prediction={self.sn2_body['prediction']}"

    def sn2_product(self) -> str:
        product = canonical_smiles(self.sn2_body["prediction"])
        expected = canonical_smiles(EXPECTED_SN2_PRODUCT)
        assert product == expected, f"expected {expected}, got {product}"
        return f"canonical product={product}"

    def pdf_ingestion(self) -> str:
        self.pdf_body = self._predict(
            SN2_REACTANTS,
            "SN2",
            conditions={"solvent": "DMF"},
            pdf_context=[str(PDF_FIXTURE)],
        )
        self._assert_prediction_contract(self.pdf_body)
        metadata = self.pdf_body["metadata"]
        results = metadata.get("ingestion_results") or []
        assert results and results[0]["success"], results
        assert metadata.get("document_ids"), metadata
        self.pdf_checksum = metadata["document_ids"][0]
        self.pdf_document_id = results[0]["db_document_id"]
        assert self.pdf_document_id, results[0]
        return (
            f"checksum={self.pdf_checksum[:12]}... "
            f"document={self.pdf_document_id}"
        )

    def pdf_retrieval(self) -> str:
        contexts = self.pdf_body["metadata"].get("retrieved_context") or []
        assert contexts, self.pdf_body["metadata"]
        joined = " ".join(
            str(context.get("content", "")) for context in contexts
        )
        assert "SN2" in joined or "DMF" in joined, joined[:500]
        sources = {
            context.get("source")
            for context in contexts
            if context.get("source")
        }
        assert sources, contexts
        retrieval = [
            context.get("retrieval") or {} for context in contexts
        ]
        dense = any(item.get("dense_rank") for item in retrieval)
        bm25 = any(item.get("bm25_rank") for item in retrieval)
        return (
            f"{len(contexts)} chunks; sources={sorted(sources)}; "
            f"dense={dense}; bm25={bm25}"
        )

    def pdf_reingestion(self) -> str:
        body = self._predict(
            SN2_REACTANTS,
            "SN2",
            conditions={"solvent": "DMF"},
            pdf_context=[str(PDF_FIXTURE)],
        )
        self._assert_prediction_contract(body)
        results = body["metadata"].get("ingestion_results") or []
        assert results and results[0]["success"], results
        assert results[0]["db_document_id"] == self.pdf_document_id, results
        return f"reused document={self.pdf_document_id}"

    def second_user_pdf(self) -> str:
        self.second_user_email = (
            f"e2e_live_second_{uuid4().hex[:10]}@example.com"
        )
        registered = self._json(
            self._request(
                "POST",
                "/auth/register",
                expected=201,
                json={
                    "email": self.second_user_email,
                    "password": PASSWORD,
                },
            )
        )
        self.second_user_id = registered["user"]["id"]
        self.user_ids.append(self.second_user_id)
        key = registered["api_key"]["api_key"]
        body = self._predict(
            SN2_REACTANTS,
            "SN2",
            conditions={"solvent": "DMF"},
            pdf_context=[str(PDF_FIXTURE)],
            key=key,
        )
        self._assert_prediction_contract(body)
        results = body["metadata"].get("ingestion_results") or []
        assert results and results[0]["success"], results
        second_document_id = results[0]["db_document_id"]
        assert second_document_id != self.pdf_document_id, results
        contexts = body["metadata"].get("retrieved_context") or []
        joined = " ".join(
            str(context.get("content", "")) for context in contexts
        )
        assert "SN2" in joined or "DMF" in joined, joined[:500]
        return (
            f"second_user={self.second_user_id}; "
            f"document={second_document_id}"
        )

    def plain_run_persisted(self) -> str:
        row = self._fetchone(
            """
            SELECT wr.id, wr.status,
                   (SELECT count(*) FROM predictions p
                    WHERE p.workflow_run_id = wr.id) AS prediction_count
            FROM workflow_runs wr
            WHERE wr.user_id = :user_id AND wr.smiles = :smiles
            ORDER BY wr.created_at DESC
            LIMIT 1
            """,
            {"user_id": UUID(self.user_id), "smiles": "CCO"},
        )
        assert row is not None, "workflow run not found"
        assert row["status"] == "completed", row
        assert row["prediction_count"] >= 1, row
        return f"run={row['id']}; predictions={row['prediction_count']}"

    def sn2_run_persisted(self) -> str:
        row = self._fetchone(
            """
            SELECT wr.id, wr.status,
                   (SELECT count(*) FROM predictions p
                    WHERE p.workflow_run_id = wr.id) AS prediction_count
            FROM workflow_runs wr
            WHERE wr.user_id = :user_id AND wr.smiles = :smiles
            ORDER BY wr.created_at DESC
            LIMIT 1
            """,
            {"user_id": UUID(self.user_id), "smiles": SN2_REACTANTS},
        )
        assert row is not None, "workflow run not found"
        assert row["status"] == "completed", row
        assert row["prediction_count"] >= 1, row
        return f"run={row['id']}; predictions={row['prediction_count']}"

    def pdf_document_persisted(self) -> str:
        row = self._fetchone(
            """
            SELECT id, ingestion_status, chunk_count, bm25_indexed
            FROM documents
            WHERE user_id = :user_id AND checksum_sha256 = :checksum
            ORDER BY created_at DESC
            LIMIT 1
            """,
            {
                "user_id": UUID(self.user_id),
                "checksum": self.pdf_checksum,
            },
        )
        assert row is not None, "document not found"
        assert row["ingestion_status"] == "completed", row
        assert row["chunk_count"] > 0, row
        assert row["bm25_indexed"] is True, row
        return (
            f"document={row['id']}; chunks={row['chunk_count']}; "
            "bm25_indexed=True"
        )

    def reingestion_is_idempotent(self) -> str:
        rows = self._fetchall(
            """
            SELECT id FROM documents
            WHERE user_id = :user_id AND checksum_sha256 = :checksum
            """,
            {
                "user_id": UUID(self.user_id),
                "checksum": self.pdf_checksum,
            },
        )
        assert len(rows) == 1, rows
        return "one document row for repeated upload"

    def pdf_isolation(self) -> str:
        rows = self._fetchall(
            """
            SELECT id, user_id FROM documents
            WHERE checksum_sha256 = :checksum
              AND user_id IN (:first_user, :second_user)
            """,
            {
                "checksum": self.pdf_checksum,
                "first_user": UUID(self.user_id),
                "second_user": UUID(self.second_user_id),
            },
        )
        assert len(rows) == 2, rows
        owners = {str(row["user_id"]) for row in rows}
        assert owners == {self.user_id, self.second_user_id}, owners
        return f"documents={len(rows)}; owners={len(owners)}"

    def logout(self) -> str:
        self._request(
            "POST",
            "/auth/logout",
            expected=200,
            headers=self._headers(),
        )
        response = self._request(
            "GET",
            "/auth/me",
            expected=403,
            headers=self._headers(),
        )
        return f"current key revoked ({response.status_code})"

    def streamlit_health(self) -> str:
        response = self.session.get(
            "http://127.0.0.1:8501/_stcore/health",
            timeout=5,
        )
        assert response.status_code == 200, response.status_code
        return response.text.strip() or "ok"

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
        if not self.check("api.health", self.health):
            return self.finalize()
        if not self.check("auth.register", self.register):
            return self.finalize()

        self.check("auth.duplicate_register", self.duplicate_registration)
        self.check("auth.login_and_me", self.login_and_me)
        self.check("auth.me", self.me)
        self.check("auth.missing_key", self.missing_key)
        self.check("auth.invalid_key", self.invalid_key)
        self.check("auth.missing_scope", self.missing_scope)
        self.check("auth.revoked_key", self.revoked_key)
        self.check("validation.invalid_smiles", self.invalid_smiles)

        self.check("prediction.plain", self.plain_prediction)
        self.check(
            "prediction.plain_success",
            self.plain_success,
            severity="warn",
        )
        self.check("db.plain_run", self.plain_run_persisted)
        self.check("prediction.pcc", self.pcc_prediction)
        self.check(
            "prediction.pcc_success",
            self.pcc_success,
            severity="warn",
        )
        self.check(
            "prediction.pcc_product",
            self.pcc_product,
            severity="warn",
        )
        self.check("prediction.sn2", self.sn2_prediction)
        self.check(
            "prediction.sn2_success",
            self.sn2_success,
            severity="warn",
        )
        self.check(
            "prediction.sn2_product",
            self.sn2_product,
            severity="warn",
        )
        self.check("db.sn2_run", self.sn2_run_persisted)

        self.check("pdf.ingestion", self.pdf_ingestion)
        self.check("pdf.retrieval", self.pdf_retrieval)
        self.check("pdf.document_persisted", self.pdf_document_persisted)
        self.check("pdf.reingestion", self.pdf_reingestion)
        self.check(
            "pdf.reingestion_idempotent",
            self.reingestion_is_idempotent,
        )
        self.check("pdf.second_user", self.second_user_pdf)
        self.check("pdf.isolation", self.pdf_isolation)

        self.check("auth.logout", self.logout)
        self.check("streamlit.health", self.streamlit_health, severity="warn")
        self.check("db.cleanup", self.cleanup_data)
        return self.finalize()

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
                "live HTTP API, PostgreSQL, PDF ingestion, Chroma/BM25, "
                "remote reaction model, and configured LLM verifier"
            ),
            "base_url": self.base_url,
            "pdf_fixture": str(PDF_FIXTURE),
            "expected_products": {
                "pcc": EXPECTED_PCC_PRODUCT,
                "sn2": EXPECTED_SN2_PRODUCT,
                "note": "Exact products are WARN-only; API contracts are hard.",
            },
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
        markdown = f"""# Chem Process Studio Live E2E Report

Generated: {report['generated_at']}

## Result

- Total: {summary['total']}
- Passed: {summary['passed']}
- Failed: {summary['failed']}
- Warnings: {summary['warned']}
- API: {self.base_url}
- PDF fixture: `{PDF_FIXTURE}`

## Interpretation

Hard failures cover API contracts, authentication and scopes, citations,
PostgreSQL persistence, and user isolation. The exact remote-model products
`{EXPECTED_PCC_PRODUCT}` and `{EXPECTED_SN2_PRODUCT}` are WARN-only because
the deployed model is not asserted to be chemistry-accurate.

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
        description="Run live E2E checks against the running API."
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
    return LiveE2E(
        base_url=args.base_url,
        db_url=args.db_url,
        timeout=args.timeout,
        cleanup=args.cleanup,
    ).run()


if __name__ == "__main__":
    raise SystemExit(main())
