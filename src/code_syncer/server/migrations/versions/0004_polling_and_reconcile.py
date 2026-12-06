"""probe leases, probe errors and the reconcile schedule of sync jobs

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07 09:00:00
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

from code_syncer.server.models import UTCDateTime

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("sync_jobs") as batch:
        batch.add_column(sa.Column("probe_token_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("probe_expires_at", UTCDateTime(), nullable=True))
        batch.add_column(sa.Column("last_probe_at", UTCDateTime(), nullable=True))
        batch.add_column(sa.Column("probe_error_code", sa.String(40), nullable=True))
        batch.add_column(sa.Column("probe_error_message", sa.Text(), nullable=True))
        batch.add_column(sa.Column("next_reconcile_at", UTCDateTime(), nullable=True))
    op.create_index("ix_sync_jobs_next_probe", "sync_jobs", ["next_probe_at"])
    op.create_index("ix_sync_jobs_next_reconcile", "sync_jobs", ["next_reconcile_at"])
    # Jobs saved before this revision start their schedules as a save would (design
    # §9.5). Bound in Python: UTCDateTime decides how a timestamp is stored.
    jobs = sa.table(
        "sync_jobs",
        sa.column("id", sa.String()),
        sa.column("poll_interval", sa.Integer()),
        sa.column("reconcile_interval", sa.Integer()),
        sa.column("next_probe_at", UTCDateTime()),
        sa.column("next_reconcile_at", UTCDateTime()),
        sa.column("deleted_at", UTCDateTime()),
    )
    now = datetime.now(UTC)
    connection = op.get_bind()
    live = jobs.c.deleted_at.is_(None)
    connection.execute(
        sa.update(jobs).where(live, jobs.c.poll_interval.is_not(None)).values(next_probe_at=now)
    )
    rows = connection.execute(
        sa.select(jobs.c.id, jobs.c.reconcile_interval).where(
            live, jobs.c.reconcile_interval.is_not(None)
        )
    ).all()
    for job_id, interval in rows:
        connection.execute(
            sa.update(jobs)
            .where(jobs.c.id == job_id)
            .values(next_reconcile_at=now + timedelta(seconds=interval))
        )


def downgrade() -> None:
    op.drop_index("ix_sync_jobs_next_reconcile", table_name="sync_jobs")
    op.drop_index("ix_sync_jobs_next_probe", table_name="sync_jobs")
    with op.batch_alter_table("sync_jobs") as batch:
        batch.drop_column("next_reconcile_at")
        batch.drop_column("probe_error_message")
        batch.drop_column("probe_error_code")
        batch.drop_column("last_probe_at")
        batch.drop_column("probe_expires_at")
        batch.drop_column("probe_token_hash")
