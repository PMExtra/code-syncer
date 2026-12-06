"""Job webhooks: management and receiving (design §9.6, REQ-TRG-03)."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from code_syncer.core.providers import PayloadError, secret_digest, webhook_provider
from code_syncer.core.rules import make_rule
from code_syncer.server import audit
from code_syncer.server.errors import ApiError, not_found, unprocessable
from code_syncer.server.models import (
    GitServer,
    JobConfigRevision,
    JobRemote,
    SyncJob,
    Team,
    Webhook,
    utcnow,
)
from code_syncer.server.security import generate_token
from code_syncer.server.services import platform
from code_syncer.server.services import runs as run_service

if TYPE_CHECKING:
    from code_syncer.server.config import Settings
    from code_syncer.server.team_scope import TeamContext

MAX_BODY = 1 << 20  # bytes
FAILURE_LIMIT = 30
FAILURE_WINDOW = 300.0  # seconds
MAX_SOURCES = 10_000
_UNUSED_HASH = secret_digest("")  # verified against when no webhook matches


class FailureThrottle:
    """Failed verifications per source, bounded in memory (design §9.6).

    As with login throttling, entries still counting are never evicted; when the
    table is full, sources it cannot track are refused rather than left unlimited.
    """

    def __init__(self, limit: int, window: float, max_keys: int) -> None:
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self.entries: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = 0.0

    def _expire(self, key: str, now: float) -> deque[float] | None:
        q = self.entries.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self.entries[key]
            return None
        return q

    def _full(self, now: float) -> bool:
        if len(self.entries) < self.max_keys:
            return False
        if now - self._last_sweep >= 1.0:  # a full table is swept at most once a second
            self._last_sweep = now
            for key in list(self.entries):
                self._expire(key, now)
        return len(self.entries) >= self.max_keys

    def throttled(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._expire(key, now)
            return len(q) >= self.limit if q is not None else self._full(now)

    def record(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            if key not in self.entries and self._full(now):
                return
            self.entries.setdefault(key, deque(maxlen=self.limit)).append(now)


throttle = FailureThrottle(FAILURE_LIMIT, FAILURE_WINDOW, MAX_SOURCES)


# ---- management -------------------------------------------------------------


def url(settings: Settings, webhook: Webhook) -> str:
    path = f"/hooks/{webhook.provider}/{webhook.public_id}"
    return settings.server_url.origin + path if settings.server_url else path


def live_webhook(db: Session, job_id: str) -> Webhook | None:
    return db.scalars(
        select(Webhook).where(Webhook.job_id == job_id, Webhook.deleted_at.is_(None))
    ).first()


def _source_provider(db: Session, job_id: str) -> str | None:
    return db.scalar(
        select(GitServer.provider)
        .join(JobRemote, JobRemote.git_server_id == GitServer.id)
        .where(
            JobRemote.job_id == job_id,
            JobRemote.role == "source",
            JobRemote.enabled.is_(True),  # a job may keep disabled sources around
            JobRemote.deleted_at.is_(None),
            GitServer.deleted_at.is_(None),
        )
    )


def _lock_job(ctx: TeamContext, job: SyncJob) -> None:
    """Serialized with deleting the job, and with other webhook changes to it."""
    if not platform.lock_live(ctx.db, SyncJob, job.id):
        raise not_found("job")


def _audit(
    ctx: TeamContext,
    action: str,
    webhook: Webhook,
    before: dict[str, object] | None = None,
    **change: object,
) -> None:
    audit.record(
        ctx.db,
        action,
        "webhook",
        webhook.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        before=None if before is None else {"job_id": webhook.job_id, **before},
        after={"job_id": webhook.job_id, **change},
    )


def save(ctx: TeamContext, job: SyncJob, enabled: bool) -> tuple[Webhook, str | None]:
    """Create the job's webhook (returning its secret, once) or switch it on or off."""
    _lock_job(ctx, job)
    webhook = live_webhook(ctx.db, job.id)
    if webhook is not None:
        if webhook.enabled != enabled:
            webhook.enabled = enabled
            _audit(ctx, "webhook.update", webhook, before={"enabled": not enabled}, enabled=enabled)
        return webhook, None
    provider = _source_provider(ctx.db, job.id) or ""
    if webhook_provider(provider) is None:
        raise unprocessable("the source's git server cannot send webhooks")
    secret = generate_token()
    webhook = Webhook(
        job_id=job.id,
        provider=provider,
        public_id=generate_token(),
        secret_hash=secret_digest(secret),
        enabled=enabled,
    )
    ctx.db.add(webhook)
    ctx.db.flush()
    _audit(ctx, "webhook.create", webhook, provider=provider, enabled=enabled)
    return webhook, secret


def rotate_secret(ctx: TeamContext, job: SyncJob) -> tuple[Webhook, str]:
    _lock_job(ctx, job)
    webhook = live_webhook(ctx.db, job.id)
    if webhook is None:
        raise not_found("webhook")
    secret = generate_token()
    webhook.secret_hash = secret_digest(secret)
    _audit(ctx, "webhook.rotate_secret", webhook)
    return webhook, secret


def delete(ctx: TeamContext, job: SyncJob) -> None:
    _lock_job(ctx, job)
    webhook = live_webhook(ctx.db, job.id)
    if webhook is None:
        raise not_found("webhook")
    webhook.deleted_at = utcnow()
    _audit(ctx, "webhook.delete", webhook)


def delete_for_job(db: Session, job_id: str) -> None:
    """A deleted job takes its webhook with it."""
    webhook = live_webhook(db, job_id)
    if webhook is not None:
        webhook.deleted_at = utcnow()


# ---- receiving --------------------------------------------------------------


def receive(
    db: Session, kind: str, public_id: str, headers: Mapping[str, str], body: bytes, source: str
) -> None:
    """Handle one delivery; raises ApiError for what is refused (design §9.6)."""
    if throttle.throttled(source):
        raise _throttled()
    provider = webhook_provider(kind)
    row = db.execute(
        select(Webhook, SyncJob)
        .join(SyncJob, SyncJob.id == Webhook.job_id)
        .join(Team, Team.id == SyncJob.team_id)
        .where(
            Webhook.public_id == public_id,
            Webhook.provider == kind,
            Webhook.deleted_at.is_(None),
            SyncJob.deleted_at.is_(None),
            Team.deleted_at.is_(None),
        )
    ).first()
    # Failures against a real webhook count for it alone: every webhook of one GitLab
    # shares its address, and one with a stale secret must not block the others.
    key = f"{source} {row.Webhook.id}" if row is not None else source
    if row is not None and throttle.throttled(key):
        raise _throttled()
    # Verify even when nothing matched, so that the answer takes as long either way.
    secret_hash = row.Webhook.secret_hash if row is not None else _UNUSED_HASH
    verified = provider is not None and provider.verify(headers, body, secret_hash)
    if row is None or provider is None or not verified:
        throttle.record(key)
        raise ApiError(401, "WEBHOOK_REJECTED", "webhook rejected")
    webhook, job = row.Webhook, row.SyncJob
    try:
        events = provider.parse(headers, body)
    except PayloadError as exc:
        raise ApiError(400, "INVALID_PAYLOAD", "not a supported webhook payload") from exc
    triggered = _trigger(db, webhook, job, [e.ref for e in events])
    webhook.last_delivery_at = utcnow()
    webhook.last_delivery_result = "triggered" if triggered else "ignored"


def _throttled() -> ApiError:
    return ApiError(429, "TOO_MANY_REQUESTS", "too many failed webhook deliveries")


def _trigger(db: Session, webhook: Webhook, job: SyncJob, refs: list[str]) -> bool:
    """Queue a webhook run for the refs the job's rules map; False when nothing is."""
    if not refs or not webhook.enabled or not job.enabled:
        return False
    if _source_provider(db, job.id) != webhook.provider:
        return False  # the source moved to another platform since the webhook was made
    snapshot = db.scalar(
        select(JobConfigRevision.snapshot).where(JobConfigRevision.id == job.current_revision_id)
    )
    if snapshot is None:
        return False
    from code_syncer.server.services.jobs import rules_from_snapshot

    rules = [
        make_rule(r.key, r.source_pattern, r.target_pattern, r.excludes, r.non_ff, r.prune)
        for r in rules_from_snapshot(snapshot)
    ]
    mapped = sorted({ref for ref in refs if any(r.map_source(ref) is not None for r in rules)})
    if not mapped:
        return False
    # Locked like a save or a team deletion would: the run joins the job as it is.
    if not platform.lock_live(db, SyncJob, job.id):
        return False
    db.refresh(job)
    try:
        run_service.trigger(db, job, "webhook", refs=mapped, detail=f"{webhook.provider} webhook")
    except run_service.JobNotRunnable:
        return False
    return True
