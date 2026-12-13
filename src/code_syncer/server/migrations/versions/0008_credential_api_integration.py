"""API integration as a per-credential switch (ADR-0020)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13 18:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing credentials start with it off (design §11.1). A plain ADD COLUMN: a
    # rebuilt SQLite table would trip the foreign keys that point to credentials.
    op.add_column(
        "credentials",
        sa.Column("api_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("credentials", "api_enabled")  # native on SQLite 3.35+, no rebuild
