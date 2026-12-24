"""Add history incomplete

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-24 17:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import transactions_web.db

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("links", schema=None) as batch_op:
        batch_op.add_column(sa.Column("history_incomplete", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.add_column(sa.Column("history_retried_at", transactions_web.db.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("links", schema=None) as batch_op:
        batch_op.drop_column("history_retried_at")
        batch_op.drop_column("history_incomplete")
