"""index the operation audit for newest-first queries

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06 09:00:00
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_audit_logs_team_id", table_name="audit_logs")
    op.create_index("ix_audit_logs_team_created", "audit_logs", ["team_id", "created_at", "id"])
    op.create_index("ix_audit_logs_created", "audit_logs", ["created_at", "id"])
    op.create_index("ix_audit_logs_object", "audit_logs", ["object_id"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_object", table_name="audit_logs")
    op.drop_index("ix_audit_logs_created", table_name="audit_logs")
    op.drop_index("ix_audit_logs_team_created", table_name="audit_logs")
    op.create_index("ix_audit_logs_team_id", "audit_logs", ["team_id"])
