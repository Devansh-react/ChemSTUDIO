"""Shared pytest fixtures for unit and integration tests."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

# psycopg's async driver requires the Selector loop on Windows. This must run
# before any async database module is imported.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

TEST_ARTIFACTS = Path(
    tempfile.mkdtemp(prefix="chemstudio-pytest-")
)
os.environ["CHROMA_PERSIST_DIRECTORY"] = str(
    TEST_ARTIFACTS / "chroma"
)
os.environ["BM25_INDEX_PATH"] = str(
    TEST_ARTIFACTS / "bm25_index.json"
)

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio_test",
)


def ensure_test_database(test_url: str) -> None:
    """Create the test database when it does not exist yet."""
    db_url = make_url(test_url)
    database_name = db_url.database
    if not database_name:
        return

    admin_engine = create_engine(
        db_url.set(database="postgres").render_as_string(hide_password=False),
        isolation_level="AUTOCOMMIT",
    )
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": database_name},
            ).scalar()
            if exists is None:
                conn.execute(text(f'CREATE DATABASE "{database_name}"'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_artifacts():
    yield
    shutil.rmtree(TEST_ARTIFACTS, ignore_errors=True)


@pytest.fixture(scope="session")
def test_engine():
    """Synchronous engine used to set up and assert against the test database."""
    from database.models import Base

    ensure_test_database(TEST_DATABASE_URL)
    engine = create_engine(TEST_DATABASE_URL)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
def api_client(test_engine):
    """FastAPI TestClient wired to the test database."""
    from fastapi.testclient import TestClient

    import api.auth
    import api.auth_routes
    from api.main import app
    from database.database import Database
    from database.service import DatabaseService

    db = Database(TEST_DATABASE_URL)
    db.initialize()
    service = DatabaseService(db)

    app.dependency_overrides[api.auth.get_db_service] = lambda: service
    app.dependency_overrides[api.auth_routes.get_db_service] = lambda: service

    with TestClient(app) as client:
        yield client

    app.dependency_overrides.clear()


@pytest.fixture
def registered_user(api_client):
    """Register a unique user and return their credentials and API key."""
    from uuid import uuid4

    email = f"pytest_{uuid4().hex[:12]}@example.com"
    password = "SecurePass123!"
    response = api_client.post(
        "/auth/register",
        json={
            "email": email,
            "password": password,
            "full_name": "Pytest User",
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    return {
        "email": email,
        "password": password,
        "user_id": payload["user"]["id"],
        "api_key": payload["api_key"]["api_key"],
        "headers": {"X-API-Key": payload["api_key"]["api_key"]},
    }
