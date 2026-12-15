"""Run queue: triggers, claiming with leases, completion and retry (design §9, ADR-0006)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Row, Select, and_, event, func, insert, or_, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Session

from code_syncer.core import ssh
from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import (
    RunStatus,
    decide_retry,
    has_changes,
    merge_scope,
    run_outcome,
    source_settled,
)
from code_syncer.core.plan import CHANGE_ACTIONS, ItemStatus, PlanItem
from code_syncer.core.policy import Remote, Violation, check, effective_access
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
    Team,
    Worker,
    new_id,
    utcnow,
)
from code_syncer.server.run_logs import RunLogStore
from code_syncer.server.security import constant_time_equals, generate_token, token_digest
from code_syncer.server.services import credential_events, notify_events
from code_syncer.server.services import policy as policy_service

if TYPE_CHECKING:
    from code_syncer.server.config import Settings
    from code_syncer.server.security import Vault

log = logging.getLogger(__name__)
DEFAULT_TOKEN_USERNAME = "oauth2"  # noqa: S105 - a username, not a secret
SSH_KEY = "ssh_key"
CLAIM_PAGE = 100
AFFINITY_WINDOW = timedelta(seconds=30)  # design §9.3
ONLINE_WINDOW = timedelta(seconds=60)  # seen this recently: online (design §10.5)
CLAIM_CHUNK_MIN = 10  # candidates whose context is loaded together, at least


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
            now = utcnow()
            if trigger_type in ("manual", "config") and (
                queued.not_before is not None and queued.not_before > now
            ):
                # A person is waiting: skip a retry's backoff, but keep when it became
                # claimable, from which its affinity window runs (design §9.3).
                queued.not_before = now
            run = queued
        else:
            run = Run(id=new_id(), job_id=job.id, team_id=job.team_id, scope=scope)
            # Affinity: the worker that ran the job last has its mirror warm (§9.3).
            # A worker that lost its last run's lease may be gone: no preference then.
            last = db.execute(
                select(Run.worker_id, Run.error_code)
                .where(Run.job_id == job.id, Run.worker_id.is_not(None))
                .order_by(Run.started_at.desc())
                .limit(1)
            ).first()
            if last is not None and last.error_code != ErrorCode.LEASE_EXPIRED:
                run.preferred_worker_id = last.worker_id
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
    """Claim up to ``max_runs`` queued runs this worker can take (design §9.3).

    The queue is walked page by page: runs this worker cannot take (other zones) at the
    head must not hide the ones it can. Each page's jobs, revisions and servers are
    loaded in a few queries, not per candidate. A candidate that fails unexpectedly is
    failed itself, so it cannot make every later claim fail and block the queue.
    """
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
        select(
            Run.id,
            Run.created_at,
            Run.job_id,
            Run.preferred_worker_id,
            func.coalesce(Run.not_before, Run.created_at),
        )
        .join(SyncJob, SyncJob.id == Run.job_id)
        .join(Team, Team.id == Run.team_id)
        .where(
            Run.status == RunStatus.QUEUED,
            or_(Run.not_before.is_(None), Run.not_before <= now),
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
            Team.deleted_at.is_(None),
            Run.job_id.not_in(busy),
        )
        .order_by(Run.created_at, Run.id)
        .limit(CLAIM_PAGE)
    )
    specs: list[RunSpec] = []
    try:
        _walk_queue(db, worker, queue, capacity, specs, settings, vault, logs)
    except Exception as exc:
        if not database_trouble(exc):
            raise
        # The database, not a run: leave the runs queued. Runs claimed so far are
        # committed and must still reach the worker; with none, the worker sees an
        # error and tries again later.
        log.warning("database error while claiming; claim cut short", exc_info=True)
        db.rollback()
        if not specs:
            raise
    return specs


def database_trouble(exc: BaseException) -> bool:
    """Lock timeouts, deadlocks and lost connections: the database's fault, not a run's."""
    return isinstance(exc, OperationalError) or (
        isinstance(exc, DBAPIError) and exc.connection_invalidated
    )


def _walk_queue(
    db: Session,
    worker: Worker,
    queue: Select[str, datetime, str, str | None, datetime],
    capacity: int,
    specs: list[RunSpec],
    settings: Settings,
    vault: Vault,
    logs: RunLogStore,
) -> None:
    """Claim into ``specs`` until full, page by page and chunk by chunk."""
    chunk_size = max(2 * capacity, CLAIM_CHUNK_MIN)
    after: tuple[datetime, str] | None = None
    while len(specs) < capacity:
        page = queue
        if after is not None:
            page = queue.where(
                or_(
                    Run.created_at > after[0],
                    and_(Run.created_at == after[0], Run.id > after[1]),
                )
            )
        rows = db.execute(page).all()
        candidates = [_Candidate(r[0], r[1], r[2]) for r in rows]
        held = _held_for_others(db, worker, rows)
        db.commit()  # end the read transaction; every claim below is its own
        # Context is loaded a chunk at a time: a worker with room for one run should
        # not read a whole page of snapshots to claim the first candidate.
        for start in range(0, len(candidates), chunk_size):
            if len(specs) >= capacity:
                return
            chunk = candidates[start : start + chunk_size]
            context = ClaimContext.load(db, {c.job_id for c in chunk})
            for candidate in chunk:
                if len(specs) >= capacity:
                    return
                if candidate.run_id in held:
                    continue
                try:
                    spec = _claim_one(db, worker, candidate, context, settings, vault, logs)
                except Exception as exc:
                    if database_trouble(exc):
                        raise  # see claim()
                    log.exception("cannot claim run %s; failing it", candidate.run_id)
                    db.rollback()
                    _fail_unclaimable(db, candidate.run_id, candidate.job_id, exc, settings)
                    continue
                if spec is not None:
                    specs.append(spec)
        if len(candidates) < CLAIM_PAGE:
            return
        after = (candidates[-1].created_at, candidates[-1].run_id)


_QueueRow = Row[str, datetime, str, str | None, datetime]  # id, created, job, preferred, ready


def _held_for_others(
    db: Session,
    worker: Worker,
    rows: Sequence[_QueueRow],
) -> set[str]:
    """Runs still kept for the online active worker they prefer (affinity, §9.3).

    The window runs from when a run became claimable: its own time, or the end of the
    job's previous run if it waited behind one. Read here rather than written when a run
    ends, so that ending a run takes no lock on the job's queued run.
    """
    now = utcnow()
    others = {r[3] for r in rows if r[3] and r[3] != worker.id}
    if not others:
        return set()
    online = set(
        db.scalars(
            select(Worker.id).where(
                Worker.id.in_(others),
                Worker.deleted_at.is_(None),
                Worker.status == "active",
                Worker.last_seen_at >= now - ONLINE_WINDOW,
            )
        )
    )
    kept = [r for r in rows if r[3] in online]
    if not kept:
        return set()
    ended: dict[str, datetime | None] = {
        job_id: last
        for job_id, last in db.execute(
            select(Run.job_id, func.max(Run.finished_at))
            .where(Run.job_id.in_({r[2] for r in kept}), Run.finished_at.is_not(None))
            .group_by(Run.job_id)
        )
    }
    held: set[str] = set()
    for r in kept:
        claimable = max(r[4], ended.get(r[2]) or r[4])
        if now - claimable < AFFINITY_WINDOW:
            held.add(r[0])
    return held


@dataclass(frozen=True)
class _Candidate:
    run_id: str
    created_at: datetime
    job_id: str


@dataclass(frozen=True)
class _JobRow:
    id: str
    team_id: str
    current_revision_id: str | None


@dataclass(frozen=True)
class _RevisionRow:
    id: str
    number: int
    snapshot: dict[str, Any]


@dataclass(frozen=True)
class _ServerRow:
    id: str
    name: str
    provider: str
    http_url: str | None
    ca_bundle: str | None
    zone_id: str
    default_access: str
    deleted: bool
    ssh_url: str | None = None
    ssh_known_hosts: str | None = None


@dataclass
class ClaimContext:
    """What deciding and building the claims of one queue page needs, loaded in bulk.

    Plain values rather than ORM objects: a rollback after a failed candidate expires
    every loaded object, and reloading them one by one is what the bulk load avoids.
    """

    jobs: dict[str, _JobRow]
    revisions: dict[str, _RevisionRow]
    servers: dict[str, _ServerRow]
    overrides: dict[tuple[str, str], str]  # (team id, server id) -> access
    flows: dict[tuple[str, str], str]  # (source zone, target zone) -> policy

    @classmethod
    def load(cls, db: Session, job_ids: set[str]) -> ClaimContext:
        jobs = {
            row.id: _JobRow(row.id, row.team_id, row.current_revision_id)
            for row in db.execute(
                select(SyncJob.id, SyncJob.team_id, SyncJob.current_revision_id).where(
                    SyncJob.id.in_(job_ids)
                )
            )
        }
        revision_ids = {j.current_revision_id for j in jobs.values() if j.current_revision_id}
        revisions = {
            row.id: _RevisionRow(row.id, row.number, row.snapshot)
            for row in db.execute(
                select(
                    JobConfigRevision.id, JobConfigRevision.number, JobConfigRevision.snapshot
                ).where(JobConfigRevision.id.in_(revision_ids))
            )
        }
        server_ids: set[str] = set()
        for revision in revisions.values():
            try:
                server_ids |= _server_ids(revision.snapshot)
            except KeyError, TypeError:
                continue  # a malformed snapshot fails its own candidate, not the page
        servers = {
            row.id: _ServerRow(
                row.id,
                row.name,
                row.provider,
                row.http_url,
                row.ca_bundle,
                row.zone_id,
                row.default_access,
                row.deleted_at is not None,
                row.ssh_url,
                row.ssh_known_hosts,
            )
            for row in db.execute(
                select(
                    GitServer.id,
                    GitServer.name,
                    GitServer.provider,
                    GitServer.http_url,
                    GitServer.ca_bundle,
                    GitServer.zone_id,
                    GitServer.default_access,
                    GitServer.deleted_at,
                    GitServer.ssh_url,
                    GitServer.ssh_known_hosts,
                ).where(GitServer.id.in_(server_ids))
            )
        }
        overrides = policy_service.overrides(db, {j.team_id for j in jobs.values()}, servers)
        flows = policy_service.flow_policies(db, {s.zone_id for s in servers.values()})
        db.commit()
        return cls(jobs, revisions, servers, overrides, flows)

    def resolve(self, job_id: str) -> tuple[_JobRow, _RevisionRow, dict[str, _ServerRow]] | None:
        """The job, its current revision and the servers of its enabled remotes."""
        job = self.jobs.get(job_id)
        revision = self.revisions.get(job.current_revision_id or "") if job else None
        if job is None or revision is None:
            return None
        return job, revision, {i: self.servers[i] for i in _server_ids(revision.snapshot)}

    def violations(
        self, job: _JobRow, revision: _RevisionRow, servers: dict[str, _ServerRow]
    ) -> list[Violation]:
        """Access and flow re-evaluated for the revision about to run (design §5.3)."""
        live = {i: s for i, s in servers.items() if not s.deleted}
        access = {
            i: effective_access(s.default_access, self.overrides.get((job.team_id, i)))
            for i, s in live.items()
        }
        remotes = [
            Remote(str(r["name"]), str(r["role"]), str(r["git_server_id"]))
            for r in revision.snapshot["remotes"]
            if r["enabled"]
        ]
        return check(remotes, access, {i: s.zone_id for i, s in live.items()}, self.flows)


def _server_ids(snapshot: dict[str, Any]) -> set[str]:
    return {str(e["git_server_id"]) for e in snapshot["remotes"] if e["enabled"]}


def _claim_one(
    db: Session,
    worker: Worker,
    candidate: _Candidate,
    context: ClaimContext,
    settings: Settings,
    vault: Vault,
    logs: RunLogStore,
) -> RunSpec | None:
    """Claim one run and commit it, or leave it alone.

    Each claim is its own transaction: holding the row locks of several jobs at once
    could deadlock with a transaction that takes them in another order.
    """
    resolved = _resolve(context, candidate)
    if resolved is None:
        return None
    # A run the policy forbids ends whichever worker walks past it: it must not wait
    # for a worker of its zones, which may never come (design §5.3).
    denied = context.violations(*resolved)
    if not denied and not covers(worker, resolved[2]):
        return None
    # The context was read a moment ago; a job saved since must run its new revision
    # (REQ-EXE-01). One query per run about to be claimed or denied, none for the others.
    current = db.scalar(select(SyncJob.current_revision_id).where(SyncJob.id == candidate.job_id))
    if current != resolved[0].current_revision_id:
        fresh = ClaimContext.load(db, {candidate.job_id})
        resolved = _resolve(fresh, candidate)
        if resolved is None:
            return None
        denied = fresh.violations(*resolved)
        if not denied and not covers(worker, resolved[2]):
            return None
    if denied:
        # The policy facts are as old as the chunk; denial is final, so confirm it on
        # fresh ones (a cost only on this path).
        fresh = ClaimContext.load(db, {candidate.job_id})
        resolved = _resolve(fresh, candidate)
        if resolved is None:
            return None
        denied = fresh.violations(*resolved)
        if denied:
            _deny(db, candidate.run_id, candidate.job_id, denied, settings)
            return None
        if not covers(worker, resolved[2]):
            return None
    job, revision, servers = resolved
    token = generate_token()
    started = utcnow()
    try:
        with db.begin_nested():
            result = db.execute(
                update(Run)
                .where(Run.id == candidate.run_id, Run.status == RunStatus.QUEUED)
                .values(
                    status=RunStatus.RUNNING,
                    worker_id=worker.id,
                    config_revision_id=revision.id,
                    lease_token_hash=token_digest(token),
                    lease_expires_at=started + timedelta(seconds=settings.lease_seconds),
                    started_at=started,
                    log_path=logs.relative_path(candidate.run_id, candidate.created_at),
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                return None
    except IntegrityError:
        return None  # another worker started this job concurrently
    run = db.get(Run, candidate.run_id, populate_existing=True)
    if run is None:
        raise RuntimeError(f"run {candidate.run_id} vanished while being claimed")
    # Raises if the spec cannot be built: the caller rolls the claim back and ends the
    # run as unclaimable, the job locked before the run (design §9.3).
    spec = _build_spec(db, run, job, revision, servers, token, settings, vault)
    db.commit()
    return spec


def _resolve(
    context: ClaimContext, candidate: _Candidate
) -> tuple[_JobRow, _RevisionRow, dict[str, _ServerRow]] | None:
    return context.resolve(candidate.job_id)


def covers(worker: Worker, servers: dict[str, _ServerRow]) -> bool:
    """REQ-EXE-04: only workers covering every remote zone."""
    return worker.all_zones or {s.zone_id for s in servers.values()} <= set(worker.zones)


def _lock_job(db: Session, job_id: str) -> None:
    """Lock a job row, with a write that changes nothing (see ``_lock_run``).

    Ending a queued run during a claim takes the job before the run, as saving,
    disabling or deleting the job does (it updates the job, then cancels its queued
    runs); the other order deadlocks with them on PostgreSQL (design §9.3).
    """
    db.execute(
        update(SyncJob)
        .where(SyncJob.id == job_id)
        .values(version=SyncJob.version, updated_at=SyncJob.updated_at)  # not onupdate
        .execution_options(synchronize_session=False)
    )


def _deny(
    db: Session, run_id: str, job_id: str, denied: list[Violation], settings: Settings
) -> None:
    """End a queued run whose revision the access or flow policy forbids (ADR-0010)."""
    _lock_job(db, job_id)
    if not _lock_run(db, run_id, Run.status == RunStatus.QUEUED):
        db.rollback()  # claimed, canceled or finished meanwhile: not ours to end
        return
    run = db.get(Run, run_id, populate_existing=True)
    if run is None:
        db.rollback()
        return
    message = "; ".join(v.message for v in denied)
    complete(db, run, [], ErrorCode.POLICY_DENIED, message, settings)
    db.commit()


def _fail_unclaimable(
    db: Session, run_id: str, job_id: str, exc: Exception, settings: Settings
) -> None:
    """End a queued run that made claiming fail, so it stops blocking the queue."""
    message = redact(f"cannot claim run: {type(exc).__name__}: {exc}")
    try:
        _lock_job(db, job_id)
        if not _lock_run(db, run_id, Run.status == RunStatus.QUEUED):
            db.rollback()  # claimed, canceled or finished meanwhile: not ours to end
            return
        run = db.get(Run, run_id, populate_existing=True)
        if run is None:
            db.rollback()
            return
        complete(db, run, [], ErrorCode.INTERNAL_ERROR, message, settings)
        db.commit()
        return
    except Exception:
        log.exception("cannot complete unclaimable run %s; marking it failed directly", run_id)
        db.rollback()
    try:
        # The bare minimum, without job health or retry: whatever broke the claim may
        # also break the full completion.
        db.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == RunStatus.QUEUED)
            .values(
                status=RunStatus.FAILED,
                finished_at=utcnow(),
                error_code=ErrorCode.INTERNAL_ERROR,
                error_message=message,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
    except Exception:
        log.exception("cannot mark run %s failed; it stays queued", run_id)
        db.rollback()


def _build_spec(
    db: Session,
    run: Run,
    job: _JobRow,
    revision: _RevisionRow,
    servers: dict[str, _ServerRow],
    token: str,
    settings: Settings,
    vault: Vault,
) -> RunSpec:
    from code_syncer.server.services.jobs import rules_from_snapshot

    versions: dict[str, int] = {}
    remotes = [
        remote_spec(db, remote, servers[remote["git_server_id"]], job.team_id, vault, versions)
        for remote in revision.snapshot["remotes"]
        if remote["enabled"]
    ]
    run.credential_versions = versions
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


def remote_spec(
    db: Session,
    remote: dict[str, Any],
    server: _ServerRow,
    team_id: str,
    vault: Vault,
    versions: dict[str, int],
) -> RemoteSpec:
    """One remote of a revision snapshot as a worker receives it, secret included.

    The version of the credential handed out goes into ``versions`` (design §8.8).
    """
    cred = db.get(Credential, remote["credential_id"])
    if cred is None or cred.deleted_at is not None or cred.team_id != team_id:
        raise ValueError(f"credential of remote {remote['name']} is unavailable")
    versions[cred.id] = cred.secret_version
    base, username, known_hosts = transport(
        cred.kind, cred.username, server.http_url, server.ssh_url, server.ssh_known_hosts
    )
    secret = vault.decrypt(cred.secret_ciphertext, cred.key_version, f"credential:{cred.id}")
    return RemoteSpec(
        id=remote["id"],
        role=remote["role"],
        name=remote["name"],
        url=f"{base}/{remote['repo_path']}",
        provider=server.provider,
        ca_bundle=server.ca_bundle,
        ssh_known_hosts=known_hosts,
        credential=CredentialSpec(kind=cred.kind, username=username, secret=secret),
    )


def transport(
    kind: str,
    username: str,
    http_url: str | None,
    ssh_url: str | None,
    ssh_known_hosts: str | None,
) -> tuple[str, str, str | None]:
    """Base URL, login user and host keys for a credential (design §8.9, ADR-0022).

    SSH keys go over SSH, every other kind over HTTP(S). A server missing the address
    (or host keys) fails the run rather than falling back to the other transport.
    """
    if kind == SSH_KEY:
        if not ssh_url or not ssh_known_hosts:
            raise ValueError("the git server has no SSH URL or host keys")
        address = ssh.parse_address(ssh_url)
        return address.url(), ssh.login_user(username, address), ssh_known_hosts
    if not http_url:
        raise ValueError("the git server has no HTTP(S) URL")
    return http_url.rstrip("/"), username or DEFAULT_TOKEN_USERNAME, None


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
        run.log_size += logs.append(run.log_path, redact(text), run.log_size)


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
    if error is ErrorCode.LEASE_EXPIRED and run.cancel_requested:
        # A stopping worker cut short a run the user had canceled: canceled, not
        # retried, as when its lease expires (design §9.3).
        error = ErrorCode.CANCELED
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
    status = RunStatus(run.status)
    job = db.get(SyncJob, run.job_id)
    # Recording what a run saw makes polling skip it, so only a run that dealt with all
    # of it may (design §9.5). A dry run synced nothing, a scoped run only some refs; a
    # run of an earlier revision did not apply the current configuration; and transient
    # failures must stay visible to polling once retries run out.
    if (
        job is not None
        and report.source_fingerprint
        and not run.dry_run
        and run.scope is None
        and run.config_revision_id == job.current_revision_id
        and source_settled(status, error, items)
    ):
        job.source_fingerprint = report.source_fingerprint
    return status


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
    if run.log_path:
        _finish_log(db, run, run.log_path, settings)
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
    _mark_invalid_credentials(db, run, items, error, message, error_remote_id, settings)
    retrying = False
    if status is RunStatus.SUCCEEDED:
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
        if decision.streak_over:
            job.retry_attempt = 0
        if decision.retry and job.enabled and job.deleted_at is None:
            retrying = True
            job.retry_attempt += 1
            trigger(
                db,
                job,
                "retry",
                refs=decision.scope,
                delay_seconds=decision.delay_seconds,
                detail=f"retry {job.retry_attempt} after run {run.id}",
            )
    # Failures are told once the retries give up (design §13.1).
    notify_events.run_events(
        db, run, job, items, status, error, message, settings, retrying=retrying
    )
    db.flush()


# ---- history and current state (REQ-AUD-02, REQ-AUD-08, ADR-0017) ----------

STATE_BATCH = 500
# RefState-only status: the ref existed before but a later full scan no longer saw it.
REF_STATE_INVALID = "invalid"


_LOGS_TO_FINISH = "code_syncer.logs_to_finish"


def _finish_log(db: Session, run: Run, relative: str, settings: Settings) -> None:
    """Notes whether the log was cut, and merges its tail once the run's end is committed.

    Log files never stand in the way of recording a run: a log that cannot be read is
    reported and left as it is (design §14.3).
    """
    logs = RunLogStore(settings.log_dir, settings.log_max_bytes)
    try:
        run.log_truncated = logs.truncated(relative, run.log_size) or run.log_truncated
    except Exception:
        log.warning("cannot read the log of run %s", run.id, exc_info=True)
    db.info.setdefault(_LOGS_TO_FINISH, []).append((logs, relative, run.log_size))


@event.listens_for(Session, "after_commit")
def _finish_logs_after_commit(db: Session) -> None:
    if db.in_nested_transaction():
        return  # a savepoint (as in trigger()), not the end of the transaction
    for logs, relative, received in db.info.pop(_LOGS_TO_FINISH, []):
        try:
            logs.finish(relative, received)
        except Exception:
            log.warning("cannot finish run log %s", relative, exc_info=True)


@event.listens_for(Session, "after_rollback")
def _forget_logs_after_rollback(db: Session) -> None:
    if db.in_nested_transaction():
        return
    db.info.pop(_LOGS_TO_FINISH, None)  # the runs did not end after all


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
    settings: Settings,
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
    handed_out = run.credential_versions or {}
    for remote in revision.snapshot["remotes"]:
        if remote["id"] in remote_ids:
            cred = db.get(Credential, remote["credential_id"])
            if cred is not None and changed_since(cred, handed_out.get(cred.id)):
                continue  # failed with a secret that has since been replaced
            if cred is not None:
                cred.status = "invalid"
                cred.last_checked_at = utcnow()
                cred.last_error = message or "authentication failed"
                credential_events.invalid(db, cred, settings)


def changed_since(cred: Credential, version: int | None) -> bool:
    """Whether the credential's secret changed after ``version`` was handed out.

    Runs and probes handed out before versions were recorded have none: as before,
    their AUTH_FAILED counts.
    """
    return version is not None and cred.secret_version != version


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
