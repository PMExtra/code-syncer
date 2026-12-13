"""indexes for data retention; log_size as a big integer

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-13 12:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

# The clean-up queries of design §14.3.
INDEXES = (
    ("ix_runs_finished", "runs", ["finished_at"]),
    ("ix_runs_config_revision", "runs", ["config_revision_id"]),
    ("ix_ref_results_status_scanned", "ref_results", ["status", "scanned_at"]),
    ("ix_ref_results_action_scanned", "ref_results", ["action", "scanned_at"]),
    ("ix_ref_states_last_run", "ref_states", ["last_run_id"]),
)


KEPT_LOG = sa.text("has_changes = true AND log_path IS NOT NULL")


def upgrade() -> None:
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)
    op.create_index(
        "ix_runs_log_expiry",
        "runs",
        ["finished_at"],
        sqlite_where=KEPT_LOG,
        postgresql_where=KEPT_LOG,
    )
    # The cap limits what is stored, not what a run may log (design §14.3). SQLite's
    # INTEGER already holds 64 bits, and rebuilding its runs table would break the
    # foreign keys that point to it.
    if _postgres():
        op.alter_column("runs", "log_size", type_=sa.BigInteger(), existing_type=sa.Integer())


def downgrade() -> None:
    if _postgres():
        op.alter_column("runs", "log_size", type_=sa.Integer(), existing_type=sa.BigInteger())
    op.drop_index("ix_runs_log_expiry", table_name="runs")
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)


def _postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"
