"""Run queue: triggers, claiming with leases, completion and retry (design §9, ADR-0006)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import RunStatus, decide_retry, has_changes, merge_scope, run_outcome
from code_syncer.core.plan import CHANGE_ACTIONS, ItemStatus, PlanItem
from code_syncer.core.protocol import (
    CredentialSpec,
    LeaseResponse,
    RemoteSpec,
    RunResultReport,
    RunSpec,
)
from code_syncer.core.redact import redact
from code_syncer.server.errors import ApiError
from code_syncer.server.models import (
    Credential,
    GitServer,
    JobConfigRevision,
    RefResult,
    RefState,
    Run,
    RunTrigger,
    SyncJob,
    Worker,
    new_id,
    utcnow,
)
from code_syncer.server.security import constant_time_equals, generate_token, token_digest

if TYPE_CHECKING:
    from code_syncer.server.config import Settings
    from code_syncer.server.run_logs import RunLogStore
    from code_syncer.server.security import Vault

log = logging.getLogger(__name__)
DEFAULT_TOKEN_USERNAME = "oauth2"  # noqa: S105 - a username, not a secret
CLAIM_PAGE = 100


class JobNotRunnable(Exception):
    pass


# ---- triggers -------------------------------------------------------------


def trigger(
    db: Session,
    job: SyncJob,
    trigger_type: str,
    *,
    actor_user_id: str | None = None,
    refs: list[str] | None = None,
    detail: str = "",
    delay_seconds: float = 0.0,
) -> tuple[Run, bool]:
    """Merge into the job's queued run, or queue a new one (REQ-TRG-05, design §9.2)."""
    if job.deleted_at is not None or not job.enabled:
        raise JobNotRunnable(job.id)
    scope = None if refs is None else sorted(set(refs))
    is_queued = (Run.job_id == job.id, Run.status == RunStatus.QUEUED, Run.dry_run.is_(False))
    for _ in range(3):
        # Lock the job's queued run before reading it (a write that changes nothing).
        # Neither a claim nor another trigger can then slip in between the read and the
        # merge: a claimed run's scope is fixed in the spec its worker holds, and two
        # merges computed from the same read would lose one of the scopes.
        locked = db.execute(
            update(Run)
            .where(*is_queued)
            .values(status=RunStatus.QUEUED)
            .execution_options(synchronize_session=False)
        )
        queued = None
        if locked.rowcount:  # type: ignore[attr-defined]
            queued = db.scalars(
                select(Run).where(*is_queued).execution_options(populate_existing=True)
            ).first()
        merged = queued is not None
        if queued is not None:
            queued.scope = merge_scope(queued.scope, scope)
            run = queued
        else:
            run = Run(id=new_id(), job_id=job.id, team_id=job.team_id, scope=scope)
            if delay_seconds:
                run.not_before = utcnow() + timedelta(seconds=delay_seconds)
        try:
            with db.begin_nested():
                db.add(run)
                db.add(
                    RunTrigger(
                        run_id=run.id,
                        type=trigger_type,
                        actor_user_id=actor_user_id,
                        refs=scope,
                        detail=detail,
                    )
                )
                db.flush()
        except IntegrityError:
            continue  # a concurrent trigger created the queued run; merge into it
        return run, merged
    raise RuntimeError("could not queue run")


def cancel_queued_runs(db: Session, job: SyncJob, reason: str) -> None:
    # One conditional UPDATE: a run a worker claims at this moment is left to that worker.
    db.execute(
        update(Run)
        .where(Run.job_id == job.id, Run.status == RunStatus.QUEUED)
        .values(
            status=RunStatus.CANCELED,
            finished_at=utcnow(),
            error_code=ErrorCode.CANCELED,
            error_message=reason,
        )
        .execution_options(synchronize_session=False)
    )


def _lock_run(db: Session, run_id: str, *conditions: Any) -> bool:
    """Lock a run row if it still meets ``conditions``, with a write that changes nothing.

    Decisions that read a run and then write it (lease checks, lease reaping, cancel)
    take this first, so that two of them cannot both act on the same earlier state.
    An UPDATE is used rather than SELECT ... FOR UPDATE, which SQLite ignores.
    """
    result = db.execute(
        update(Run)
        .where(Run.id == run_id, *conditions)
        .values(status=Run.status)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount == 1)  # type: ignore[attr-defined]


def cancel(db: Session, run: Run) -> None:
    if not _lock_run(db, run.id, Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING])):
        raise ApiError(409, "RUN_FINISHED", "run has already finished")
    db.refresh(run)  # the caller's copy may predate a claim or a completion
    if run.status == RunStatus.QUEUED:
        run.status = RunStatus.CANCELED
        run.finished_at = utcnow()
        run.error_code = ErrorCode.CANCELED
        run.error_message = "canceled by user"
    else:
        run.cancel_requested = True  # delivered in the next lease renewal (design §9.3)


# ---- worker side ----------------------------------------------------------


def claim(
    db: Session,
    worker: Worker,
    max_runs: int,
    settings: Settings,
    vault: Vault,
    logs: RunLogStore,
) -> list[RunSpec]:
    if worker.status != "active":
        return []
    running = (
        db.scalar(
            select(func.count())
            .select_from(Run)
            .where(Run.worker_id == worker.id, Run.status == RunStatus.RUNNING)
        )
        or 0
    )
    capacity = min(max_runs, worker.max_concurrency - running)
    if capacity <= 0:
        return []
    now = utcnow()
    busy = select(Run.job_id).where(Run.status == RunStatus.RUNNING)
    queue = (
        select(Run)
        .join(SyncJob, SyncJob.id == Run.job_id)
        .where(
            Run.status == RunStatus.QUEUED,
            or_(Run.not_before.is_(None), Run.not_before <= now),
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
            Run.job_id.not_in(busy),
        )
        .order_by(Run.created_at, Run.id)
        .limit(CLAIM_PAGE)
    )
    specs: list[RunSpec] = []
    current: str | None = None
    try:
        last: Run | None = None
        # Walk the queue page by page: runs this worker cannot take (other zones) at
        # the head must not hide the ones it can.
        while len(specs) < capacity:
            page = queue
            if last is not None:
                page = queue.where(
                    or_(
                        Run.created_at > last.created_at,
                        and_(Run.created_at == last.created_at, Run.id > last.id),
                    )
                )
            candidates = db.scalars(page).all()
            for run in candidates:
                if len(specs) >= capacity:
                    break
                current = run.id
                spec = _claim_one(db, worker, run, settings, vault, logs)
                if spec is not None:
                    specs.append(spec)
            current = None
            if len(candidates) < CLAIM_PAGE:
                break
            last = candidates[-1]
        db.commit()
    except Exception:
        log.exception("claim stopped at run %s", current or "(between runs)")
        db.rollback()
        if not specs:
            raise
        # Runs claimed so far are committed and their specs must still reach the
        # worker: a later failure ends the walk, not the call.
    return specs


def _claim_one(
    db: Session,
    worker: Worker,
    run: Run,
    settings: Settings,
    vault: Vault,
    logs: RunLogStore,
) -> RunSpec | None:
    """Claim one run and commit it, or leave it alone.

    Each claim is its own transaction: holding the row locks of several jobs at once
    could deadlock with a transaction that takes them in another order.
    """
    job = db.get(SyncJob, run.job_id)
    revision = db.get(JobConfigRevision, job.current_revision_id) if job else None
    if job is None or revision is None:
        return None
    servers = _servers(db, revision)
    if not worker.all_zones and not {s.zone_id for s in servers.values()} <= set(worker.zones):
        return None  # REQ-EXE-04: only workers covering every remote zone
    token = generate_token()
    started = utcnow()
    try:
        with db.begin_nested():
            result = db.execute(
                update(Run)
                .where(Run.id == run.id, Run.status == RunStatus.QUEUED)
                .values(
                    status=RunStatus.RUNNING,
                    worker_id=worker.id,
                    config_revision_id=revision.id,
                    lease_token_hash=token_digest(token),
                    lease_expires_at=started + timedelta(seconds=settings.lease_seconds),
                    started_at=started,
                    log_path=logs.relative_path(run.id, run.created_at),
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                return None
    except IntegrityError:
        return None  # another worker started this job concurrently
    db.refresh(run)
    try:
        spec = _build_spec(db, run, job, revision, servers, token, settings, vault)
    except Exception as exc:
        log.exception("cannot build run spec for %s", run.id)
        complete(db, run, [], ErrorCode.INTERNAL_ERROR, f"cannot build run spec: {exc}", settings)
        db.commit()
        return None
    db.commit()
    return spec


def _servers(db: Session, revision: JobConfigRevision) -> dict[str, GitServer]:
    ids = {e["git_server_id"] for e in revision.snapshot["remotes"] if e["enabled"]}
    return {s.id: s for s in db.scalars(select(GitServer).where(GitServer.id.in_(ids)))}


def _build_spec(
    db: Session,
    run: Run,
    job: SyncJob,
    revision: JobConfigRevision,
    servers: dict[str, GitServer],
    token: str,
    settings: Settings,
    vault: Vault,
) -> RunSpec:
    from code_syncer.server.services.jobs import rules_from_snapshot

    remotes = []
    for remote in revision.snapshot["remotes"]:
        if not remote["enabled"]:
            continue
        server = servers[remote["git_server_id"]]
        cred = db.get(Credential, remote["credential_id"])
        if cred is None or cred.deleted_at is not None or cred.team_id != job.team_id:
            raise ValueError(f"credential of remote {remote['name']} is unavailable")
        if not server.http_url:
            raise ValueError(f"git server {server.name} has no HTTPS URL")
        secret = vault.decrypt(cred.secret_ciphertext, cred.key_version, f"credential:{cred.id}")
        remotes.append(
            RemoteSpec(
                id=remote["id"],
                role=remote["role"],
                name=remote["name"],
                url=f"{server.http_url.rstrip('/')}/{remote['repo_path']}",
                provider=server.provider,
                ca_bundle=server.ca_bundle,
                credential=CredentialSpec(
                    kind=cred.kind, username=cred.username or DEFAULT_TOKEN_USERNAME, secret=secret
                ),
            )
        )
    return RunSpec(
        run_id=run.id,
        job_id=job.id,
        revision=revision.number,
        dry_run=run.dry_run,
        scope=run.scope,
        remotes=remotes,
        rules=rules_from_snapshot(revision.snapshot),
        lease_token=token,
        lease_seconds=settings.lease_seconds,
        timeout_seconds=int(revision.snapshot["timeout_seconds"]),
    )


def leased_run(db: Session, worker: Worker, run_id: str, lease_token: str) -> Run:
    """All lease-bound reports must present the live lease token (design §9.3).

    The run is locked while it is checked, so the lease cannot be reaped between this
    check and the caller's write.
    """
    live = _lock_run(
        db,
        run_id,
        Run.worker_id == worker.id,
        Run.status == RunStatus.RUNNING,
        Run.lease_expires_at > utcnow(),
    )
    run = db.get(Run, run_id, populate_existing=True) if live else None
    if (
        run is None
        or run.lease_token_hash is None
        or not constant_time_equals(run.lease_token_hash, token_digest(lease_token))
    ):
        raise ApiError(409, "LEASE_INVALID", "lease is not valid; abandon the run")
    return run


def renew(
    db: Session, worker: Worker, run_id: str, lease_token: str, settings: Settings
) -> LeaseResponse:
    run = leased_run(db, worker, run_id, lease_token)
    run.lease_expires_at = utcnow() + timedelta(seconds=settings.lease_seconds)
    return LeaseResponse(lease_expires_in=settings.lease_seconds, cancel=run.cancel_requested)


def append_log(
    db: Session, worker: Worker, run_id: str, lease_token: str, text: str, logs: RunLogStore
) -> None:
    run = leased_run(db, worker, run_id, lease_token)
    if run.log_path:
        run.log_size += logs.append(run.log_path, redact(text))


def report_result(
    db: Session, worker: Worker, run_id: str, report: RunResultReport, settings: Settings
) -> RunStatus:
    run = leased_run(db, worker, run_id, report.lease_token)
    items = []
    for r in report.ref_results:
        item = PlanItem(
            target_remote_id=r.target_remote_id,
            rule_key=r.rule_key,
            source_ref=r.source_ref,
            source_sha=r.source_sha,
            target_ref=r.target_ref,
            old_sha=r.old_sha,
            new_sha=r.new_sha,
            action=r.action,
            status=r.status,
            reason_code=r.reason_code,
            message=redact(r.message),
        )
        if item.status is ItemStatus.PENDING or (
            item.status is ItemStatus.PLANNED and not run.dry_run
        ):
            item.fail(ErrorCode.INTERNAL_ERROR, "worker reported an unfinished item")
        items.append(item)
    error = ErrorCode.CANCELED if report.canceled else report.error_code
    job = db.get(SyncJob, run.job_id)
    if job is not None and report.source_fingerprint:
        job.source_fingerprint = report.source_fingerprint
    complete(
        db,
        run,
        items,
        error,
        redact(report.error_message),
        settings,
        error_remote_id=report.error_remote_id,
        scanned_at=report.scanned_at,
    )
    return RunStatus(run.status)


# ---- completion -----------------------------------------------------------


def complete(
    db: Session,
    run: Run,
    items: list[PlanItem],
    error: ErrorCode | None,
    message: str,
    settings: Settings,
    *,
    error_remote_id: str | None = None,
    scanned_at: datetime | None = None,
) -> None:
    status = run_outcome(items, error)
    now = utcnow()
    run.status = status
    run.finished_at = now
    run.error_code = error
    run.error_message = message or None
    run.has_changes = has_changes(items)
    run.lease_token_hash = None
    run.lease_expires_at = None
    _record_results(db, run, items, scanned_at or now)
    # A clean full scan also settles the refs it did not see, even with nothing planned.
    full_scan = run.scope is None and status is RunStatus.SUCCEEDED
    if not run.dry_run and (items or full_scan):
        _update_ref_states(db, run, items, scanned_at or now, prune=full_scan)
    if run.dry_run:
        return
    job = db.get(SyncJob, run.job_id)
    if job is None:
        return
    _mark_invalid_credentials(db, run, items, error, message, error_remote_id)
    if status is RunStatus.SUCCEEDED:
        if job.health == "failing":
            log.info("job %s recovered", job.id)  # recovery notification: M3
        job.health = "healthy"
        job.retry_attempt = 0
    elif status in (RunStatus.PARTIAL, RunStatus.FAILED):
        job.health = "failing"
        decision = decide_retry(
            status,
            error,
            items,
            job.retry_attempt,
            settings.retry_max_attempts,
            settings.retry_base_seconds,
            scope=run.scope,
        )
        if decision.retry and job.enabled and job.deleted_at is None:
            job.retry_attempt += 1
            trigger(
                db,
                job,
                "retry",
                refs=decision.scope,
                delay_seconds=decision.delay_seconds,
                detail=f"retry {job.retry_attempt} after run {run.id}",
            )
    db.flush()


# ---- history and current state (REQ-AUD-02, REQ-AUD-08, ADR-0017) ----------

STATE_BATCH = 500
# RefState-only status: the ref existed before but a later full scan no longer saw it.
REF_STATE_INVALID = "invalid"


def _record_results(db: Session, run: Run, items: list[PlanItem], scanned_at: datetime) -> None:
    """One history row per item, ``noop`` included, in a single bulk insert."""
    if not items:
        return
    db.execute(
        insert(RefResult),
        [
            {
                "id": new_id(),
                "run_id": run.id,
                "target_remote_id": i.target_remote_id,
                "rule_key": i.rule_key,
                "source_ref": i.source_ref,
                "source_sha": i.source_sha,
                "target_ref": i.target_ref,
                "old_sha": i.old_sha,
                "new_sha": i.new_sha,
                "action": i.action,
                "status": i.status,
                "reason_code": i.reason_code,
                "message": i.message,
                "scanned_at": scanned_at,
            }
            for i in items
        ],
    )


def _update_ref_states(
    db: Session, run: Run, items: list[PlanItem], scanned_at: datetime, *, prune: bool
) -> None:
    """Upsert the latest result per target ref; a clean full scan marks unseen refs invalid.

    Rows are never deleted (REQ-AUD-08): a ref that existed before keeps its last valid
    values, and its ``scanned_at`` records when it was first found missing.
    """
    existing = {
        (row.target_remote_id, row.target_ref): (row.id, row.changed_at, row.status)
        for row in db.execute(
            select(
                RefState.id,
                RefState.target_remote_id,
                RefState.target_ref,
                RefState.changed_at,
                RefState.status,
            ).where(RefState.job_id == run.job_id)
        )
    }
    inserts: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for i in items:
        key = (i.target_remote_id, i.target_ref)
        if not i.target_ref or key in seen:
            continue  # placeholder for an unreachable target
        seen.add(key)
        changed = i.status is ItemStatus.SUCCESS and i.action in CHANGE_ACTIONS
        values: dict[str, Any] = {
            "rule_key": i.rule_key,
            "source_ref": i.source_ref,
            "source_sha": i.source_sha,
            "target_sha": i.new_sha if i.status is ItemStatus.SUCCESS else i.old_sha,
            "action": i.action,
            "status": i.status,
            "reason_code": i.reason_code,
            "scanned_at": scanned_at,
            "last_run_id": run.id,
        }
        if key in existing:
            row_id, changed_at, _ = existing[key]
            updates.append(
                {"id": row_id, **values, "changed_at": scanned_at if changed else changed_at}
            )
        else:
            inserts.append(
                {
                    "id": new_id(),
                    "job_id": run.job_id,
                    "target_remote_id": i.target_remote_id,
                    "target_ref": i.target_ref,
                    **values,
                    "changed_at": scanned_at if changed else None,
                }
            )
    if updates:
        db.execute(update(RefState), updates)  # ORM bulk UPDATE by primary key
    if inserts:
        db.execute(insert(RefState), inserts)
    if prune:
        gone = [
            row_id
            for key, (row_id, _, status) in existing.items()
            if key not in seen and status != REF_STATE_INVALID
        ]
        for start in range(0, len(gone), STATE_BATCH):
            db.execute(
                update(RefState)
                .where(RefState.id.in_(gone[start : start + STATE_BATCH]))
                .values(status=REF_STATE_INVALID, scanned_at=scanned_at, last_run_id=run.id)
                .execution_options(synchronize_session=False)
            )


def _mark_invalid_credentials(
    db: Session,
    run: Run,
    items: list[PlanItem],
    error: ErrorCode | None,
    message: str,
    error_remote_id: str | None,
) -> None:
    """AUTH_FAILED marks the remote's credential invalid (design §8.8, REQ-SRV-03)."""
    remote_ids = {i.target_remote_id for i in items if i.reason_code is ErrorCode.AUTH_FAILED}
    if error is ErrorCode.AUTH_FAILED and error_remote_id:
        remote_ids.add(error_remote_id)
    if not remote_ids or run.config_revision_id is None:
        return
    revision = db.get(JobConfigRevision, run.config_revision_id)
    if revision is None:
        return
    for remote in revision.snapshot["remotes"]:
        if remote["id"] in remote_ids:
            cred = db.get(Credential, remote["credential_id"])
            if cred is not None:
                cred.status = "invalid"
                cred.last_checked_at = utcnow()
                cred.last_error = message or "authentication failed"


def reap_expired_leases(db: Session, settings: Settings) -> int:
    """Runs whose worker vanished fail with LEASE_EXPIRED and enter retry (REQ-NFR-02).

    A run the user had asked to cancel ends as canceled instead: retrying it would run
    again exactly what was canceled.
    """
    expired = db.scalars(
        select(Run).where(Run.status == RunStatus.RUNNING, Run.lease_expires_at < utcnow())
    ).all()
    reaped = 0
    for run in expired:
        # Decide on the row as it is now, locked: since the query a result may have
        # arrived, the lease may have been renewed, or a cancel may have been requested.
        if not _lock_run(
            db, run.id, Run.status == RunStatus.RUNNING, Run.lease_expires_at < utcnow()
        ):
            db.rollback()
            continue
        db.refresh(run)
        if run.cancel_requested:
            complete(db, run, [], ErrorCode.CANCELED, "canceled; worker lease expired", settings)
        else:
            complete(db, run, [], ErrorCode.LEASE_EXPIRED, "worker lease expired", settings)
        db.commit()  # one job's locks at a time, as in claim()
        reaped += 1
    return reaped
