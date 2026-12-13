"""SSH key credentials keep their public key

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-14 01:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Derived from the private key when it is saved (ADR-0022, design §8.9).
    op.add_column("credentials", sa.Column("ssh_public_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("credentials", "ssh_public_key")
