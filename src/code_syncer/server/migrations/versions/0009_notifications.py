"""notification channels, subscriptions, states, outbox; platform settings

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-13 20:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from code_syncer.server.models import UTCDateTime

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_settings",
        sa.Column("key", sa.String(60), primary_key=True),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    )
    op.create_table(
        "notify_channels",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("team_id", sa.String(32), sa.ForeignKey("teams.id"), nullable=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("config_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("url_hint", sa.String(500), nullable=False),
        sa.Column("has_secret", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("last_delivery_at", UTCDateTime(), nullable=True),
        sa.Column("last_delivery_result", sa.Text(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
    )
    op.create_index("ix_notify_channels_team_id", "notify_channels", ["team_id"])
    where = sa.text("deleted_at IS NULL")
    op.create_index(
        "uq_notify_channels_team_name",
        "notify_channels",
        ["team_id", "name"],
        unique=True,
        sqlite_where=where,
        postgresql_where=where,
    )
    op.create_table(
        "notify_subscriptions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("channel_id", sa.String(32), sa.ForeignKey("notify_channels.id"), nullable=False),
        sa.Column("job_id", sa.String(32), sa.ForeignKey("sync_jobs.id"), nullable=True),
        sa.Column("events", sa.JSON(), nullable=False),
    )
    op.create_index("ix_notify_subscriptions_channel_id", "notify_subscriptions", ["channel_id"])
    op.create_table(
        "notify_states",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("subject_type", sa.String(20), nullable=False),
        sa.Column("subject_id", sa.String(32), nullable=False),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=True),
        sa.Column("last_sent_at", UTCDateTime(), nullable=False),
        sa.Column("suppressed_count", sa.Integer(), nullable=False),
        sa.UniqueConstraint("subject_type", "subject_id", "event", name="uq_notify_states_subject"),
    )
    op.create_table(
        "notify_outbox",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("channel_id", sa.String(32), sa.ForeignKey("notify_channels.id"), nullable=False),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", UTCDateTime(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("sent_at", UTCDateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_notify_outbox_pending", "notify_outbox", ["status", "channel_id", "created_at"]
    )
    op.create_index("ix_notify_outbox_done", "notify_outbox", ["status", "created_at"])


def downgrade() -> None:
    op.drop_table("notify_outbox")
    op.drop_table("notify_states")
    op.drop_table("notify_subscriptions")
    op.drop_index("uq_notify_channels_team_name", table_name="notify_channels")
    op.drop_table("notify_channels")
    op.drop_table("platform_settings")
