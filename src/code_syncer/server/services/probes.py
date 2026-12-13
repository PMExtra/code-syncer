"""Polling probes and scheduled reconciles (design §9.5, REQ-TRG-02/04).

A probe lists the source's refs on a worker and reports their fingerprint; only a
changed fingerprint creates a run, so polling leaves no history of its own.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import RunStatus
from code_syncer.core.protocol import ProbeReport, ProbeSpec
from code_syncer.core.redact import redact
from code_syncer.server.errors import ApiError
from code_syncer.server.models import (
    Credential,
    GitServer,
    JobConfigRevision,
    JobRemote,
    Run,
    SyncJob,
    Team,
    Worker,
    utcnow,
)
from code_syncer.server.security import constant_time_equals, generate_token, token_digest
from code_syncer.server.services import credential_events
from code_syncer.server.services import runs as run_service

if TYPE_CHECKING:
    from code_syncer.server.config import Settings
    from code_syncer.server.security import Vault

log = logging.getLogger(__name__)
PROBE_PAGE = 100
RECONCILE_BATCH = 100


@dataclass(frozen=True)
class _Due:
    job_id: str
    next_probe_at: datetime
    interval: int


def claim_probes(
    db: Session, worker: Worker, max_probes: int, settings: Settings, vault: Vault
) -> list[ProbeSpec]:
    """Lease up to ``max_probes`` due probes whose source this worker can reach.

    Each lease is its own transaction, granted by a conditional UPDATE that also moves
    ``next_probe_at`` one interval on: two workers cannot probe the same job, and a
    probe whose worker vanishes is simply retried an interval later.
    """
    if worker.status != "active" or max_probes <= 0 or not (worker.all_zones or worker.zones):
        return []
    now = utcnow()
    active = select(Run.job_id).where(Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
    query = (
        select(SyncJob.id, SyncJob.next_probe_at, SyncJob.poll_interval)
        .join(Team, Team.id == SyncJob.team_id)
        .where(
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
            SyncJob.poll_interval.is_not(None),
            SyncJob.next_probe_at <= now,
            or_(SyncJob.probe_expires_at.is_(None), SyncJob.probe_expires_at <= now),
            Team.deleted_at.is_(None),
            SyncJob.id.not_in(active),
        )
        .order_by(SyncJob.next_probe_at, SyncJob.id)
        .limit(PROBE_PAGE)
    )
    if not worker.all_zones:
        # Filter by the source's zone in SQL, so jobs of other zones at the head of the
        # queue cannot hide this worker's own. The snapshot decides below; the live
        # remotes it was built from agree with it.
        query = query.where(
            SyncJob.id.in_(
                select(JobRemote.job_id)
                .join(GitServer, GitServer.id == JobRemote.git_server_id)
                .where(
                    JobRemote.role == "source",
                    JobRemote.deleted_at.is_(None),
                    GitServer.zone_id.in_(list(worker.zones)),
                )
            )
        )
    due = [_Due(r.id, r.next_probe_at, r.poll_interval) for r in db.execute(query)]
    db.commit()
    specs: list[ProbeSpec] = []
    for start in range(0, len(due), max(2 * max_probes, 10)):
        if len(specs) >= max_probes:
            break
        chunk = due[start : start + max(2 * max_probes, 10)]
        context = run_service.ClaimContext.load(db, {d.job_id for d in chunk})
        for item in chunk:
            if len(specs) >= max_probes:
                break
            try:
                spec = _lease_one(db, worker, item, context, settings, vault)
            except Exception as exc:
                if run_service.database_trouble(exc):
                    raise
                log.exception("cannot lease probe of job %s", item.job_id)
                db.rollback()
                _record_error(db, item, ErrorCode.INTERNAL_ERROR, f"cannot probe: {exc}")
                continue
            if spec is not None:
                specs.append(spec)
    return specs


def _lease_one(
    db: Session,
    worker: Worker,
    item: _Due,
    context: run_service.ClaimContext,
    settings: Settings,
    vault: Vault,
) -> ProbeSpec | None:
    resolved = context.resolve(item.job_id)
    source = (
        next(
            (r for r in resolved[1].snapshot["remotes"] if r["role"] == "source" and r["enabled"]),
            None,
        )
        if resolved is not None
        else None
    )
    if resolved is None or source is None:
        # Never probeable as it stands: move it on rather than let it sit at the head
        # of every claim's page.
        _record_error(db, item, ErrorCode.INTERNAL_ERROR, "job has no probeable source")
        return None
    job, revision, servers = resolved
    denied = context.violations(job, revision, servers)
    if denied:
        # Not final like a run's denial: the probe is tried again an interval later.
        _record_error(db, item, ErrorCode.POLICY_DENIED, "; ".join(v.message for v in denied))
        return None
    server = servers[source["git_server_id"]]
    if not run_service.covers(worker, {server.id: server}):
        return None
    token = generate_token()
    now = utcnow()
    if not _advance(
        db,
        item,
        now,
        probe_token_hash=token_digest(token),
        probe_expires_at=now + timedelta(seconds=settings.probe_lease_seconds),
    ):
        db.rollback()
        return None  # another worker leased it, or the job changed meanwhile
    versions: dict[str, int] = {}
    try:
        remote = run_service.remote_spec(db, source, server, job.team_id, vault, versions)
    except ValueError as exc:
        db.rollback()
        _record_error(db, item, ErrorCode.INTERNAL_ERROR, f"cannot probe: {exc}")
        return None
    db.execute(
        update(SyncJob)
        .where(SyncJob.id == item.job_id)
        .values(probe_credential_version=versions.get(source["credential_id"]))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    from code_syncer.server.services.jobs import rules_from_snapshot

    return ProbeSpec(
        job_id=job.id,
        revision=revision.number,
        source=remote,
        rules=rules_from_snapshot(revision.snapshot),
        lease_token=token,
        lease_seconds=settings.probe_lease_seconds,
    )


def _advance(db: Session, item: _Due, now: datetime, **values: object) -> bool:
    """Move a still-due, unleased job's next probe one interval on, with ``values``."""
    result = db.execute(
        update(SyncJob)
        .where(
            SyncJob.id == item.job_id,
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
            SyncJob.poll_interval == item.interval,
            SyncJob.next_probe_at <= now,
            or_(SyncJob.probe_expires_at.is_(None), SyncJob.probe_expires_at <= now),
        )
        .values(next_probe_at=now + timedelta(seconds=item.interval), **values)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount == 1)  # type: ignore[attr-defined]


def _record_error(db: Session, item: _Due, code: ErrorCode, message: str) -> None:
    """A probe that could not be handed out: record why, and wait an interval."""
    now = utcnow()
    if _advance(
        db,
        item,
        now,
        last_probe_at=now,
        probe_error_code=code.value,
        probe_error_message=redact(message),
    ):
        db.commit()
    else:
        db.rollback()


def report_probe(db: Session, job_id: str, report: ProbeReport, settings: Settings) -> bool:
    """Record a probe's outcome; a changed fingerprint queues a ``poll`` run."""
    now = utcnow()
    # Lock the job while the lease is checked, as leased_run() does for runs.
    locked = db.execute(
        update(SyncJob)
        .where(
            SyncJob.id == job_id,
            SyncJob.deleted_at.is_(None),
            SyncJob.probe_expires_at > now,
        )
        .values(id=SyncJob.id)
        .execution_options(synchronize_session=False)
    )
    job = db.get(SyncJob, job_id, populate_existing=True) if locked.rowcount else None  # type: ignore[attr-defined]
    if (
        job is None
        or job.probe_token_hash is None
        or not constant_time_equals(job.probe_token_hash, token_digest(report.lease_token))
    ):
        raise ApiError(409, "LEASE_INVALID", "probe lease is not valid; drop the probe")
    job.probe_token_hash = None
    job.probe_expires_at = None
    job.last_probe_at = now
    if job.poll_interval is None:
        return False  # polling was turned off while the probe ran: nothing to record
    if report.error_code is not None or report.fingerprint is None:
        code = report.error_code or ErrorCode.INTERNAL_ERROR
        message = redact(report.error_message) or "probe failed"
        job.probe_error_code = code.value
        job.probe_error_message = message
        if code is ErrorCode.AUTH_FAILED:
            _invalidate_source_credential(
                db, job, report.revision, job.probe_credential_version, message, settings
            )
        return False
    job.probe_error_code = None
    job.probe_error_message = None
    if report.fingerprint == job.source_fingerprint:
        return False
    try:
        run_service.trigger(db, job, "poll", detail="source refs changed")
    except run_service.JobNotRunnable:
        return False  # disabled since the probe was handed out
    return True


def _invalidate_source_credential(
    db: Session,
    job: SyncJob,
    revision: int,
    version: int | None,
    message: str,
    settings: Settings,
) -> None:
    """AUTH_FAILED marks the probed source's credential invalid (design §8.8)."""
    snapshot = db.scalar(
        select(JobConfigRevision.snapshot).where(
            JobConfigRevision.job_id == job.id, JobConfigRevision.number == revision
        )
    )
    if snapshot is None:
        return
    for remote in snapshot["remotes"]:
        if remote["role"] == "source":
            cred = db.get(Credential, remote["credential_id"])
            if cred is not None and not run_service.changed_since(cred, version):
                cred.status = "invalid"
                cred.last_checked_at = utcnow()
                cred.last_error = message
                credential_events.invalid(db, cred, settings)


def schedule_reconciles(db: Session, limit: int = RECONCILE_BATCH) -> int:
    """Queue a ``reconcile`` run for every job whose reconcile is due (REQ-TRG-04)."""
    now = utcnow()
    due = db.execute(
        select(SyncJob.id, SyncJob.reconcile_interval)
        .join(Team, Team.id == SyncJob.team_id)
        .where(
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
            SyncJob.reconcile_interval.is_not(None),
            SyncJob.next_reconcile_at <= now,
            Team.deleted_at.is_(None),
        )
        .order_by(SyncJob.next_reconcile_at, SyncJob.id)
        .limit(limit)
    ).all()
    db.commit()
    queued = 0
    for job_id, interval in due:
        if interval is None:
            continue  # the query excludes it; this narrows the type
        # One job per transaction, its row locked by the conditional UPDATE: a save or
        # a team deletion meanwhile either waits for it or makes it match nothing.
        result = db.execute(
            update(SyncJob)
            .where(
                SyncJob.id == job_id,
                SyncJob.deleted_at.is_(None),
                SyncJob.enabled.is_(True),
                SyncJob.reconcile_interval == interval,
                SyncJob.next_reconcile_at <= now,
            )
            .values(next_reconcile_at=now + timedelta(seconds=interval))
            .execution_options(synchronize_session=False)
        )
        job = db.get(SyncJob, job_id, populate_existing=True) if result.rowcount else None  # type: ignore[attr-defined]
        if job is None:
            db.rollback()
            continue
        try:
            run_service.trigger(db, job, "reconcile", detail="scheduled reconcile")
        except run_service.JobNotRunnable:
            db.rollback()
            continue
        except Exception as exc:
            if run_service.database_trouble(exc):
                raise
            # One broken job must not hold back every other due reconcile.
            log.exception("cannot queue the reconcile of job %s", job_id)
            db.rollback()
            continue
        db.commit()
        queued += 1
    return queued
