"""Add PostgreSQL/pgvector document architecture.

Revision ID: 0001_document_pgvector
Revises:
Create Date: 2026-12-09
"""

from alembic import op

from database.schema_migrations import apply_document_architecture_v2

revision = "0001_document_pgvector"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_document_architecture_v2(op.get_bind())


def downgrade() -> None:
    # The previous Chroma/BM25 deployment is a rollback path, not a SQL
    # downgrade: dropping embeddings would destroy verified data. Restore the
    # pre-migration database backup and redeploy the previous application.
    raise RuntimeError(
        "Irreversible migration by design. Restore the documented database "
        "backup and use the retained Chroma rollback path."
    )
