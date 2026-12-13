"""ORM models (design §4).

Every entity except association and audit-type records carries ``deleted_at``
(REQ-AUD-06). Uniqueness constraints only apply to live rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from code_syncer.core import ssh


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Stores naive UTC, always returns aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        datetime: UTCDateTime(),
        dict[str, Any]: JSON,
        list[Any]: JSON,
    }


def live_unique(name: str, *columns: str) -> Index:
    """Unique index over rows that are not soft-deleted."""
    where = text("deleted_at IS NULL")
    return Index(name, *columns, unique=True, sqlite_where=where, postgresql_where=where)


def _id() -> Mapped[str]:
    return mapped_column(String(32), primary_key=True, default=new_id)


def _created() -> Mapped[datetime]:
    return mapped_column(default=utcnow)


# ---- platform level -------------------------------------------------------


class User(Base):
    __tablename__ = "users"
    __table_args__ = (live_unique("uq_users_username", "username"),)

    id: Mapped[str] = _id()
    username: Mapped[str] = mapped_column(String(100))
    display_name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(320), default="")
    auth_source: Mapped[str] = mapped_column(String(20), default="local")
    password_hash: Mapped[str | None] = mapped_column(String(255))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of cookie value
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime]


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (live_unique("uq_teams_slug", "slug"),)

    id: Mapped[str] = _id()
    slug: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="active")
    max_jobs: Mapped[int | None]
    max_concurrent_runs: Mapped[int | None]
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]


class TeamMember(Base):
    __tablename__ = "team_members"
    __table_args__ = (UniqueConstraint("team_id", "user_id"),)

    id: Mapped[str] = _id()
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = _created()


class Zone(Base):
    __tablename__ = "zones"
    __table_args__ = (live_unique("uq_zones_name", "name"),)

    id: Mapped[str] = _id()
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]


class ZoneFlowPolicy(Base):
    __tablename__ = "zone_flow_policies"
    __table_args__ = (UniqueConstraint("source_zone_id", "target_zone_id"),)

    id: Mapped[str] = _id()
    source_zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"))
    target_zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"))
    policy: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = _created()


class GitServer(Base):
    __tablename__ = "git_servers"
    __table_args__ = (live_unique("uq_git_servers_name", "name"),)

    id: Mapped[str] = _id()
    name: Mapped[str] = mapped_column(String(100))
    provider: Mapped[str] = mapped_column(String(20))
    http_url: Mapped[str | None] = mapped_column(String(500))
    ssh_url: Mapped[str | None] = mapped_column(String(500))
    zone_id: Mapped[str] = mapped_column(ForeignKey("zones.id"), index=True)
    ca_bundle: Mapped[str | None] = mapped_column(Text)
    ssh_known_hosts: Mapped[str | None] = mapped_column(Text)
    default_access: Mapped[str] = mapped_column(String(20), default="hidden")
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]

    @property
    def has_ca_bundle(self) -> bool:
        return bool(self.ca_bundle)

    @property
    def ssh_host_keys(self) -> list[str]:
        """``type SHA256:…`` of each registered host key (design §8.9)."""
        if not self.ssh_known_hosts:
            return []
        try:
            keys = ssh.parse_known_hosts(self.ssh_known_hosts)
        except ssh.SshError:
            return []
        return [f"{k.type} {k.fingerprint}" for k in keys]


class GitServerTeamAccess(Base):
    __tablename__ = "git_server_team_access"
    __table_args__ = (UniqueConstraint("git_server_id", "team_id"),)

    id: Mapped[str] = _id()
    git_server_id: Mapped[str] = mapped_column(ForeignKey("git_servers.id"))
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    access: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = _created()


class Worker(Base):
    __tablename__ = "workers"
    __table_args__ = (live_unique("uq_workers_name", "name"),)

    id: Mapped[str] = _id()
    name: Mapped[str] = mapped_column(String(100))
    zones: Mapped[list[Any]] = mapped_column(default=list)  # zone ids
    all_zones: Mapped[bool] = mapped_column(Boolean, default=False)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    max_concurrency: Mapped[int] = mapped_column(Integer, default=4)
    status: Mapped[str] = mapped_column(String(20), default="active")
    token_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    tls_verify: Mapped[str | None] = mapped_column(String(20))
    last_seen_at: Mapped[datetime | None]
    version: Mapped[str | None] = mapped_column(String(50))
    protocol_version: Mapped[int | None]
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]


# ---- team level -----------------------------------------------------------


class Credential(Base):
    __tablename__ = "credentials"
    __table_args__ = (live_unique("uq_credentials_team_name", "team_id", "name"),)

    id: Mapped[str] = _id()
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    git_server_id: Mapped[str] = mapped_column(ForeignKey("git_servers.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(20))
    username: Mapped[str] = mapped_column(String(200), default="")
    secret_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int] = mapped_column(Integer)
    # Bumped whenever the secret or username changes (design §8.8).
    secret_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # Of an ssh_key credential, derived when saved; not a secret (ADR-0022).
    ssh_public_key: Mapped[str | None] = mapped_column(Text)
    # Whether the platform API is used with this credential (ADR-0020, design §11.1).
    api_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    status: Mapped[str] = mapped_column(String(20), default="unknown")
    last_checked_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None]
    expiry_reminder_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_days: Mapped[int] = mapped_column(Integer, default=15)
    rotation_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    rotation_threshold_days: Mapped[int] = mapped_column(Integer, default=15)
    rotation_period_days: Mapped[int] = mapped_column(Integer, default=30)
    rotation_state: Mapped[str] = mapped_column(String(20), default="idle")
    last_rotated_at: Mapped[datetime | None]
    next_rotation_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None]


class SyncJob(Base):
    __tablename__ = "sync_jobs"
    __table_args__ = (
        live_unique("uq_sync_jobs_team_name", "team_id", "name"),
        Index("ix_sync_jobs_next_probe", "next_probe_at"),  # design §9.5
        Index("ix_sync_jobs_next_reconcile", "next_reconcile_at"),
    )

    id: Mapped[str] = _id()
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    # Optimistic concurrency: bumped only by saves that change the job (design §15).
    version: Mapped[int] = mapped_column(Integer, default=1)
    mode: Mapped[str] = mapped_column(String(20), default="mapping")
    mirror_namespaces: Mapped[list[Any]] = mapped_column(default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    poll_interval: Mapped[int | None]  # seconds; None disables polling
    reconcile_interval: Mapped[int | None]
    timeout: Mapped[int] = mapped_column(Integer, default=1800)
    source_fingerprint: Mapped[str | None] = mapped_column(String(64))
    next_probe_at: Mapped[datetime | None]
    # The probe lease (design §9.5): one worker at a time probes a job.
    probe_token_hash: Mapped[str | None] = mapped_column(String(64))
    probe_expires_at: Mapped[datetime | None]
    probe_credential_version: Mapped[int | None]  # of the source credential handed out
    last_probe_at: Mapped[datetime | None]
    probe_error_code: Mapped[str | None] = mapped_column(String(40))
    probe_error_message: Mapped[str | None] = mapped_column(Text)
    next_reconcile_at: Mapped[datetime | None]
    health: Mapped[str] = mapped_column(String(20), default="healthy")
    retry_attempt: Mapped[int] = mapped_column(Integer, default=0)
    current_revision_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None]


class JobRemote(Base):
    __tablename__ = "job_remotes"

    id: Mapped[str] = _id()
    job_id: Mapped[str] = mapped_column(ForeignKey("sync_jobs.id"), index=True)
    role: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(100))
    git_server_id: Mapped[str] = mapped_column(ForeignKey("git_servers.id"))
    repo_path: Mapped[str] = mapped_column(String(500))
    credential_id: Mapped[str] = mapped_column(ForeignKey("credentials.id"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted_at: Mapped[datetime | None]


class SyncRule(Base):
    __tablename__ = "sync_rules"

    id: Mapped[str] = _id()
    job_id: Mapped[str] = mapped_column(ForeignKey("sync_jobs.id"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    source_pattern: Mapped[str] = mapped_column(String(500))
    target_pattern: Mapped[str] = mapped_column(String(500))
    excludes: Mapped[list[Any]] = mapped_column(default=list)
    non_ff: Mapped[str] = mapped_column(String(10), default="reject")
    prune: Mapped[bool] = mapped_column(Boolean, default=False)
    target_remote_ids: Mapped[list[Any] | None] = mapped_column(JSON)
    deleted_at: Mapped[datetime | None]


class JobConfigRevision(Base):
    __tablename__ = "job_config_revisions"
    __table_args__ = (UniqueConstraint("job_id", "number"),)

    id: Mapped[str] = _id()
    job_id: Mapped[str] = mapped_column(ForeignKey("sync_jobs.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict[str, Any]]
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _created()


_QUEUED = text("status = 'queued' AND dry_run = false")
_RUNNING = text("status = 'running'")
_KEPT_LOG = text("has_changes = true AND log_path IS NOT NULL")


class Webhook(Base):
    """A job's webhook endpoint (design §9.6)."""

    __tablename__ = "webhooks"
    __table_args__ = (
        live_unique("uq_webhooks_job", "job_id"),
        UniqueConstraint("public_id", name="uq_webhooks_public_id"),
    )

    id: Mapped[str] = _id()
    job_id: Mapped[str] = mapped_column(ForeignKey("sync_jobs.id"))
    provider: Mapped[str] = mapped_column(String(20))
    public_id: Mapped[str] = mapped_column(String(64))
    secret_hash: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_delivery_at: Mapped[datetime | None]
    last_delivery_result: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        # One queued (non-dry-run) and one running run per job (ADR-0006).
        Index(
            "uq_runs_job_queued",
            "job_id",
            unique=True,
            sqlite_where=_QUEUED,
            postgresql_where=_QUEUED,
        ),
        Index(
            "uq_runs_job_running",
            "job_id",
            unique=True,
            sqlite_where=_RUNNING,
            postgresql_where=_RUNNING,
        ),
        Index("ix_runs_status_created", "status", "created_at"),
        Index("ix_runs_team_created", "team_id", "created_at"),
        Index("ix_runs_created", "created_at", "id"),  # /admin/runs (design §5.1)
        # Affinity (design §9.3): a job's last claimed run, and when its last run ended.
        Index("ix_runs_job_started", "job_id", "started_at"),
        Index("ix_runs_job_finished", "job_id", "finished_at"),
        # Data retention (design §14.3).
        Index("ix_runs_finished", "finished_at"),
        Index("ix_runs_config_revision", "config_revision_id"),
        Index(
            "ix_runs_log_expiry",
            "finished_at",
            sqlite_where=_KEPT_LOG,
            postgresql_where=_KEPT_LOG,
        ),
    )

    id: Mapped[str] = _id()
    job_id: Mapped[str] = mapped_column(ForeignKey("sync_jobs.id"), index=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    config_revision_id: Mapped[str | None] = mapped_column(ForeignKey("job_config_revisions.id"))
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    scope: Mapped[list[Any] | None] = mapped_column(JSON)  # None = whole job
    worker_id: Mapped[str | None] = mapped_column(ForeignKey("workers.id"))
    lease_token_hash: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None]
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    not_before: Mapped[datetime | None]
    # credential id -> secret_version handed out with this run (design §8.8).
    credential_versions: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    preferred_worker_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = _created()
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    error_code: Mapped[str | None] = mapped_column(String(40))
    error_message: Mapped[str | None] = mapped_column(Text)
    has_changes: Mapped[bool] = mapped_column(Boolean, default=False)
    log_path: Mapped[str | None] = mapped_column(String(300))
    # All bytes received; SQLite's INTEGER already holds 64 bits.
    log_size: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), default=0)
    log_truncated: Mapped[bool] = mapped_column(Boolean, default=False)


class RunTrigger(Base):
    __tablename__ = "run_triggers"

    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))
    actor_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    refs: Mapped[list[Any] | None] = mapped_column(JSON)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = _created()


class RefResult(Base):
    """History: one row per scanned target ref per run, ``noop`` included (ADR-0017)."""

    __tablename__ = "ref_results"
    __table_args__ = (
        # Paging a run's results in display order (design §15).
        Index("ix_ref_results_run_order", "run_id", "target_remote_id", "target_ref", "id"),
        # Data retention by outcome and age (design §14.3).
        Index("ix_ref_results_status_scanned", "status", "scanned_at"),
        Index("ix_ref_results_action_scanned", "action", "scanned_at"),
    )

    id: Mapped[str] = _id()
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"))
    target_remote_id: Mapped[str] = mapped_column(String(32))
    rule_key: Mapped[str] = mapped_column(String(300))
    source_ref: Mapped[str] = mapped_column(String(500))
    source_sha: Mapped[str | None] = mapped_column(String(64))
    target_ref: Mapped[str] = mapped_column(String(500), index=True)
    old_sha: Mapped[str | None] = mapped_column(String(64))
    new_sha: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))
    reason_code: Mapped[str | None] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text, default="")
    scanned_at: Mapped[datetime] = mapped_column(index=True)  # retention clock (§14.3)


class RefState(Base):
    """Latest result per target ref (REQ-AUD-08, design §14.4, ADR-0017)."""

    __tablename__ = "ref_states"
    __table_args__ = (
        UniqueConstraint("target_remote_id", "target_ref"),
        Index("ix_ref_states_job_status", "job_id", "status"),  # e.g. failed or invalid refs
        Index("ix_ref_states_last_run", "last_run_id"),  # runs kept for it (design §14.3)
    )

    id: Mapped[str] = _id()
    job_id: Mapped[str] = mapped_column(ForeignKey("sync_jobs.id"))
    target_remote_id: Mapped[str] = mapped_column(String(32))
    target_ref: Mapped[str] = mapped_column(String(500))
    rule_key: Mapped[str] = mapped_column(String(300))
    source_ref: Mapped[str] = mapped_column(String(500))
    source_sha: Mapped[str | None] = mapped_column(String(64))
    target_sha: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))  # ItemStatus values, or "invalid"
    reason_code: Mapped[str | None] = mapped_column(String(40))
    scanned_at: Mapped[datetime]
    last_run_id: Mapped[str] = mapped_column(String(32))
    changed_at: Mapped[datetime | None]


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        # Newest first, per team and across all (design §14.5).
        Index("ix_audit_logs_team_created", "team_id", "created_at", "id"),
        Index("ix_audit_logs_created", "created_at", "id"),
        Index("ix_audit_logs_object", "object_id"),
    )

    id: Mapped[str] = _id()
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id"))
    actor_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(60))
    object_type: Mapped[str] = mapped_column(String(40))
    object_id: Mapped[str | None] = mapped_column(String(32))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = _created()


# ---- notifications (design §13, ADR-0021) ----------------------------------


_PLATFORM_CHANNEL = text("team_id IS NULL AND deleted_at IS NULL")


class NotifyChannel(Base):
    """Where notifications go; ``team_id`` is None for a platform channel."""

    __tablename__ = "notify_channels"
    __table_args__ = (
        live_unique("uq_notify_channels_team_name", "team_id", "name"),
        # NULLs are distinct in a unique index: platform channels need their own.
        Index(
            "uq_notify_channels_platform_name",
            "name",
            unique=True,
            sqlite_where=_PLATFORM_CHANNEL,
            postgresql_where=_PLATFORM_CHANNEL,
        ),
    )

    id: Mapped[str] = _id()
    team_id: Mapped[str | None] = mapped_column(ForeignKey("teams.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(20))
    # {"url": ..., "secret": ...} as encrypted JSON: a URL may hold a key itself.
    config_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int] = mapped_column(Integer)
    url_hint: Mapped[str] = mapped_column(String(500))
    has_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_delivery_at: Mapped[datetime | None]
    last_delivery_result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None]


class NotifySubscription(Base):
    __tablename__ = "notify_subscriptions"

    id: Mapped[str] = _id()
    channel_id: Mapped[str] = mapped_column(ForeignKey("notify_channels.id"), index=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("sync_jobs.id"))  # None: whole team
    events: Mapped[list[Any]] = mapped_column(JSON)


class NotifyState(Base):
    """Quiet-period state of a fault per subject and event (design §13.2)."""

    __tablename__ = "notify_states"
    __table_args__ = (
        UniqueConstraint("subject_type", "subject_id", "event", name="uq_notify_states_subject"),
    )

    id: Mapped[str] = _id()
    subject_type: Mapped[str] = mapped_column(String(20))
    subject_id: Mapped[str] = mapped_column(String(32))
    event: Mapped[str] = mapped_column(String(40))
    fingerprint: Mapped[str] = mapped_column(String(64))
    # What the fingerprint was made of, e.g. the failed refs (design §13.1, §13.2).
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    last_sent_at: Mapped[datetime]
    suppressed_count: Mapped[int] = mapped_column(Integer, default=0)


class NotifyOutbox(Base):
    """One notification for one channel, waiting to be sent (design §13.4)."""

    __tablename__ = "notify_outbox"
    __table_args__ = (
        Index("ix_notify_outbox_pending", "status", "channel_id", "created_at"),
        Index("ix_notify_outbox_done", "status", "created_at"),
    )

    id: Mapped[str] = _id()
    channel_id: Mapped[str] = mapped_column(ForeignKey("notify_channels.id"))
    event: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(10), default="pending")  # sent, dropped
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created()
    sent_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)


class PlatformSetting(Base):
    """Platform-wide settings kept by platform admins, e.g. the notify allowlist."""

    __tablename__ = "platform_settings"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
