"""Add account unreadable since and last updated at

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-28 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import transactions_web.db

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("accounts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("unreadable_since", transactions_web.db.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("last_updated_at", transactions_web.db.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("accounts", schema=None) as batch_op:
        batch_op.drop_column("last_updated_at")
        batch_op.drop_column("unreadable_since")
