"""Add durable 24-hour API idempotency records.

Revision ID: 0002_idempotency_records
Revises: 0001_document_pgvector
Create Date: 2026-12-27
"""

from alembic import op

from database.models import IdempotencyRecord

revision = "0002_idempotency_records"
down_revision = "0001_document_pgvector"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    IdempotencyRecord.__table__.create(bind=bind, checkfirst=True)
    for index in IdempotencyRecord.__table__.indexes:
        index.create(bind=bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    IdempotencyRecord.__table__.drop(bind=bind, checkfirst=True)
