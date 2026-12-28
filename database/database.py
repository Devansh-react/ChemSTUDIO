import asyncio
import sys
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from Config.settings import get_settings
from database.models import Base


if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class Database:
    def __init__(self, database_url: str | None = None):
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._database_url = database_url or get_settings().database_url

    def initialize(self) -> None:
        if self._engine is not None:
            return
        settings = get_settings()
        self._engine = create_async_engine(
            self._database_url,
            echo=False,
            pool_pre_ping=True,
            pool_size=max(1, settings.db_pool_size),
            max_overflow=max(0, settings.db_max_overflow),
            pool_timeout=max(1.0, settings.db_pool_timeout_seconds),
            pool_recycle=max(60, settings.db_pool_recycle_seconds),
        )
        self._session_factory = async_sessionmaker(
            self._engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            self.initialize()
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._session_factory is None:
            self.initialize()
        return self._session_factory

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None


_db_instance: Database | None = None


def get_database() -> Database:
    global _db_instance
    if _db_instance is None:
        _db_instance = Database()
    return _db_instance


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    db = get_database()
    async with db.session() as session:
        yield session


async def ensure_pgvector(conn) -> None:
    """Enable pgvector before any Vector column is created."""
    from sqlalchemy import text

    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))


_REQUIRED_TABLES = (
    "users",
    "documents",
    "document_pages",
    "document_chunks",
    "document_embeddings",
    "index_manifests",
    "index_manifest_chunks",
    "cleanup_jobs",
    "audit_logs",
    "idempotency_records",
)


async def check_database_health(db: "Database | None" = None) -> dict:
    """Return sanitized database, pgvector, and HNSW readiness information.

    This is intentionally read-only. It never creates the extension or tables;
    a missing prerequisite is reported so readiness probes can fail before the
    API accepts document traffic.
    """
    from sqlalchemy import text

    database = db or get_database()
    database.initialize()
    expected_column = f"vector({int(get_settings().embedding_dimension)})"
    health: dict = {
        "available": False,
        "detail": None,
        "server_version": None,
        "pgvector_version": None,
        "embedding_column": None,
        "expected_embedding_column": expected_column,
        "hnsw_indexes": [],
        "missing_tables": [],
        "pool": None,
    }
    try:
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
            version = await session.execute(
                text("SELECT current_setting('server_version')")
            )
            health["server_version"] = version.scalar_one()
            vector_version = await session.execute(
                text(
                    "SELECT extversion FROM pg_extension "
                    "WHERE extname = 'vector'"
                )
            )
            health["pgvector_version"] = vector_version.scalar_one_or_none()

            embedding_type = await session.execute(
                text(
                    "SELECT format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a "
                    "JOIN pg_class c ON c.oid = a.attrelid "
                    "WHERE c.relname = 'document_embeddings' "
                    "AND a.attname = 'embedding' "
                    "AND NOT a.attisdropped"
                )
            )
            health["embedding_column"] = embedding_type.scalar_one_or_none()

            indexes = await session.execute(
                text(
                    "SELECT index_class.relname AS indexname, "
                    "pg_get_indexdef(index_class.oid) AS indexdef, "
                    "index_row.indisvalid AS valid "
                    "FROM pg_index index_row "
                    "JOIN pg_class index_class "
                    "ON index_class.oid = index_row.indexrelid "
                    "JOIN pg_class table_class "
                    "ON table_class.oid = index_row.indrelid "
                    "JOIN pg_am access_method "
                    "ON access_method.oid = index_class.relam "
                    "WHERE table_class.relname = 'document_embeddings' "
                    "AND access_method.amname = 'hnsw'"
                )
            )
            health["hnsw_indexes"] = [
                {
                    "name": row.indexname,
                    "definition": row.indexdef,
                    "valid": bool(row.valid),
                }
                for row in indexes
            ]

            missing = []
            for table in _REQUIRED_TABLES:
                exists = await session.scalar(
                    text("SELECT to_regclass(:name)"),
                    {"name": f"public.{table}"},
                )
                if exists is None:
                    missing.append(table)
            health["missing_tables"] = missing

        try:
            health["pool"] = database.engine.pool.status()
        except Exception:
            health["pool"] = None

        healthy = bool(
            health["pgvector_version"]
            and health["embedding_column"] == expected_column
            and any(index["valid"] for index in health["hnsw_indexes"])
            and not health["missing_tables"]
        )
        health["available"] = healthy
        if not healthy:
            health["detail"] = "Database prerequisites are incomplete."
    except Exception:
        health["available"] = False
        health["detail"] = "Database health check failed."
    return health


async def init_db() -> None:
    from database.schema_migrations import (
        finalize_document_architecture_v2,
        prepare_document_architecture_v2,
    )

    db = get_database()
    async with db.engine.begin() as conn:
        await ensure_pgvector(conn)
        # Composite ownership FKs on new tables reference documents(id, user_id);
        # the unique key must exist before create_all builds those tables.
        await conn.run_sync(prepare_document_architecture_v2)
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(finalize_document_architecture_v2)


async def close_db() -> None:
    db = get_database()
    await db.close()