"""Язык интерфейса пользователя (ru / uz).

Revision ID: 0002
Revises: 0001
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("lang", sa.String(length=8), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "lang")
