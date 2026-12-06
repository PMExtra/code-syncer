"""credential secret versions, recorded on runs and probes when handed out

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08 09:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("credentials") as batch:
        batch.add_column(
            sa.Column("secret_version", sa.Integer(), server_default="1", nullable=False)
        )
    with op.batch_alter_table("runs") as batch:
        batch.add_column(sa.Column("credential_versions", sa.JSON(), nullable=True))
    with op.batch_alter_table("sync_jobs") as batch:
        batch.add_column(sa.Column("probe_credential_version", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sync_jobs") as batch:
        batch.drop_column("probe_credential_version")
    with op.batch_alter_table("runs") as batch:
        batch.drop_column("credential_versions")
    with op.batch_alter_table("credentials") as batch:
        batch.drop_column("secret_version")
