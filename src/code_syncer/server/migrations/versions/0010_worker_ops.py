"""worker operations: affinity lookup indexes; unique platform channel names

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-13 23:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

PLATFORM_CHANNEL = sa.text("team_id IS NULL AND deleted_at IS NULL")


def upgrade() -> None:
    # A job's last claimed run, and when its last run ended: affinity (design §9.3).
    op.create_index("ix_runs_job_started", "runs", ["job_id", "started_at"])
    op.create_index("ix_runs_job_finished", "runs", ["job_id", "finished_at"])
    op.create_index(
        "uq_notify_channels_platform_name",
        "notify_channels",
        ["name"],
        unique=True,
        sqlite_where=PLATFORM_CHANNEL,
        postgresql_where=PLATFORM_CHANNEL,
    )


def downgrade() -> None:
    op.drop_index("uq_notify_channels_platform_name", table_name="notify_channels")
    op.drop_index("ix_runs_job_finished", table_name="runs")
    op.drop_index("ix_runs_job_started", table_name="runs")
