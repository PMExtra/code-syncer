"""Sync job configuration: validation, persistence and config revisions.

REQ-JOB-01/02, REQ-RULE-01/02, REQ-AUD-05, design §4.3 and §14.1.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from code_syncer.core.policy import Access
from code_syncer.core.protocol import RuleSpec
from code_syncer.core.refs import PatternError
from code_syncer.core.rules import (
    DEFAULT_MIRROR_NAMESPACES,
    literal_collisions,
    make_rule,
    mirror_rules,
)
from code_syncer.core.snapshot import content_hash
from code_syncer.server import audit
from code_syncer.server.errors import ApiError, not_found, unprocessable
from code_syncer.server.models import (
    Credential,
    GitServer,
    JobConfigRevision,
    JobRemote,
    SyncJob,
    SyncRule,
    Team,
    utcnow,
)
from code_syncer.server.schemas import JobIn, JobOut, ProbeErrorOut, RemoteOut, RuleOut
from code_syncer.server.services import platform, policy
from code_syncer.server.services import runs as run_service
from code_syncer.server.team_scope import TeamContext

SUPPORTED_CREDENTIAL_KINDS = frozenset({"token", "basic", "ssh_key"})


def has_transport(server: GitServer, kind: str) -> bool:
    """SSH keys need the SSH address and host keys, the rest HTTP(S) (design §8.9)."""
    if kind == "ssh_key":
        return bool(server.ssh_url and server.ssh_known_hosts)
    return bool(server.http_url)


# git percent-decodes ssh:// URLs (and HTTP servers may too): such paths have many
# spellings or leave the server's path prefix (design §4.3).
_PATH_FORBIDDEN = re.compile(r"[\s%?#\\\x00-\x1f\x7f]")


def normalize_repo_path(path: str) -> str:
    cleaned = path.strip().strip("/")
    if (
        not cleaned
        or "://" in cleaned
        or _PATH_FORBIDDEN.search(cleaned)
        or any(p in ("", ".", "..") for p in cleaned.split("/"))
    ):
        raise unprocessable(f"invalid repository path: {path!r}")
    return cleaned


def _validate(ctx: TeamContext, data: JobIn) -> dict[str, str]:
    """Validate and return the normalized repo path per remote name."""
    names = Counter(remote.name for remote in data.remotes)
    dup = [n for n, c in names.items() if c > 1]
    if dup:
        raise unprocessable("remote names must be unique", names=dup)
    enabled = [remote for remote in data.remotes if remote.enabled]
    if sum(1 for remote in enabled if remote.role == "source") != 1:
        raise unprocessable("a job needs exactly one enabled source remote")
    if not any(remote.role == "target" for remote in enabled):
        raise unprocessable("a job needs at least one enabled target remote")

    paths: dict[str, str] = {}
    seen: dict[tuple[str, str], str] = {}
    for remote in data.remotes:
        server = ctx.db.get(GitServer, remote.git_server_id)
        if (
            server is None
            or policy.team_access(ctx.db, ctx.team_id, [server]).get(server.id, Access.HIDDEN)
            == Access.HIDDEN
        ):
            # Deleted, or hidden from this team: either way absent (ADR-0019).
            raise unprocessable("unknown git server", remote=remote.name)
        cred = ctx.db.scalars(
            ctx.select(Credential).where(Credential.id == remote.credential_id)
        ).first()
        if cred is None:
            raise unprocessable("unknown credential", remote=remote.name)
        if cred.git_server_id != remote.git_server_id:
            raise unprocessable("credential belongs to another git server", remote=remote.name)
        if cred.kind not in SUPPORTED_CREDENTIAL_KINDS:
            raise unprocessable(f"credential kind {cred.kind} is not supported yet")
        if not has_transport(server, cred.kind):
            raise unprocessable(
                "the git server has no address for this credential's transport",
                remote=remote.name,
            )
        path = normalize_repo_path(remote.repo_path)
        key = (remote.git_server_id, path)
        if key in seen:
            # Also guarantees the source is never a target (REQ-JOB-02).
            raise unprocessable(
                "the same repository appears twice in one job", remotes=[seen[key], remote.name]
            )
        seen[key] = remote.name
        paths[remote.name] = path
    violations = policy.check_remotes(
        ctx.db, ctx.team_id, [remote.model_dump() for remote in data.remotes]
    )
    if violations:
        # Every pair that fails and why (design §5.3), the first one as the message.
        raise unprocessable(
            violations[0].message,
            violations=[
                {"remote": v.remote, "source": v.source, "message": v.message} for v in violations
            ],
        )

    target_names = {remote.name for remote in data.remotes if remote.role == "target"}
    if data.mode == "mirror":
        if data.rules:
            raise unprocessable("mirror mode does not take explicit rules")
        try:
            mirror_rules(data.mirror_namespaces or DEFAULT_MIRROR_NAMESPACES)
        except PatternError as exc:
            raise unprocessable(str(exc)) from exc
        return paths

    if not data.rules:
        raise unprocessable("mapping mode needs at least one rule")
    parsed = []
    for index, r in enumerate(data.rules):
        if r.targets is not None:
            unknown = [t for t in r.targets if t not in target_names]
            if unknown or not r.targets:
                raise unprocessable(
                    "rule targets must be target remote names", rule=index, unknown=unknown
                )
        try:
            parsed.append(
                make_rule(
                    str(index),
                    r.source_pattern,
                    r.target_pattern,
                    r.excludes,
                    r.non_ff,
                    r.prune,
                    r.targets,
                )
            )
        except PatternError as exc:
            raise unprocessable(str(exc), rule=index) from exc
    collisions = literal_collisions(parsed)
    if collisions:
        a, b = collisions[0]
        raise unprocessable("two rules write the same target ref", rules=[int(a.key), int(b.key)])
    return paths


def _sync_children(ctx: TeamContext, job: SyncJob, data: JobIn, paths: dict[str, str]) -> None:
    db = ctx.db
    existing_remotes = {
        e.id: e
        for e in db.scalars(
            select(JobRemote).where(JobRemote.job_id == job.id, JobRemote.deleted_at.is_(None))
        )
    }
    kept: set[str] = set()
    by_name: dict[str, JobRemote] = {}
    for remote in data.remotes:
        if remote.id is not None:
            row = existing_remotes.get(remote.id)
            if row is None:
                raise unprocessable("unknown remote id", remote=remote.name)
        else:
            row = JobRemote(job_id=job.id)
            db.add(row)
        row.name, row.role, row.git_server_id = remote.name, remote.role, remote.git_server_id
        row.repo_path, row.credential_id, row.enabled = (
            paths[remote.name],
            remote.credential_id,
            remote.enabled,
        )
        by_name[remote.name] = row
        if remote.id:
            kept.add(remote.id)
    now = utcnow()
    for remote_id, row in existing_remotes.items():
        if remote_id not in kept:
            row.deleted_at = now
    db.flush()

    existing_rules = {
        r.id: r
        for r in db.scalars(
            select(SyncRule).where(SyncRule.job_id == job.id, SyncRule.deleted_at.is_(None))
        )
    }
    kept_rules: set[str] = set()
    for position, r in enumerate(data.rules if data.mode == "mapping" else []):
        if r.id is not None:
            rule = existing_rules.get(r.id)
            if rule is None:
                raise unprocessable("unknown rule id", rule=position)
            kept_rules.add(r.id)
        else:
            rule = SyncRule(job_id=job.id)
            db.add(rule)
        rule.position = position
        rule.source_pattern = r.source_pattern
        rule.target_pattern = r.target_pattern or r.source_pattern
        rule.excludes = list(r.excludes)
        rule.non_ff = r.non_ff.value
        rule.prune = r.prune
        rule.target_remote_ids = (
            None if r.targets is None else [by_name[name].id for name in r.targets]
        )
    for rid, rule in existing_rules.items():
        if rid not in kept_rules:
            rule.deleted_at = now
    db.flush()


def _remotes(ctx: TeamContext, job: SyncJob) -> list[JobRemote]:
    return list(
        ctx.db.scalars(
            select(JobRemote)
            .where(JobRemote.job_id == job.id, JobRemote.deleted_at.is_(None))
            .order_by(JobRemote.role.desc(), JobRemote.name)
        )
    )


def _rules(ctx: TeamContext, job: SyncJob) -> list[SyncRule]:
    return list(
        ctx.db.scalars(
            select(SyncRule)
            .where(SyncRule.job_id == job.id, SyncRule.deleted_at.is_(None))
            .order_by(SyncRule.position)
        )
    )


def build_snapshot(ctx: TeamContext, job: SyncJob) -> dict[str, Any]:
    """Executable configuration only; ids included, no secrets (design §14.1)."""
    return {
        "mode": job.mode,
        "mirror_namespaces": list(job.mirror_namespaces),
        "timeout_seconds": job.timeout,
        "poll_interval_seconds": job.poll_interval,
        "reconcile_interval_seconds": job.reconcile_interval,
        "remotes": [
            {
                "id": e.id,
                "name": e.name,
                "role": e.role,
                "git_server_id": e.git_server_id,
                "repo_path": e.repo_path,
                "credential_id": e.credential_id,
                "enabled": e.enabled,
            }
            for e in _remotes(ctx, job)
        ],
        "rules": [
            {
                "id": r.id,
                "position": r.position,
                "source_pattern": r.source_pattern,
                "target_pattern": r.target_pattern,
                "excludes": list(r.excludes),
                "non_ff": r.non_ff,
                "prune": r.prune,
                "target_remote_ids": r.target_remote_ids,
            }
            for r in _rules(ctx, job)
        ],
    }


def _sync_content(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The part of a snapshot that decides which refs go where, without the ids and
    settings (credentials, timeout, triggers) that leave the outcome of a sync alone."""
    names = {r["id"]: r["name"] for r in snapshot["remotes"]}
    return {
        "mode": snapshot["mode"],
        "mirror_namespaces": snapshot["mirror_namespaces"],
        "remotes": sorted(
            (r["name"], r["role"], r["git_server_id"], r["repo_path"], r["enabled"])
            for r in snapshot["remotes"]
        ),
        "rules": [
            (
                r["source_pattern"],
                r["target_pattern"],
                r["excludes"],
                r["non_ff"],
                r["prune"],
                r["target_remote_ids"] and sorted(names.get(i, i) for i in r["target_remote_ids"]),
            )
            for r in snapshot["rules"]
        ],
    }


def version_conflict(current: int) -> ApiError:
    return ApiError(
        412,
        "VERSION_CONFLICT",
        "the job was changed by someone else; reload it and apply your changes again",
        {"current_version": current},
    )


def check_version(job: SyncJob, expected: int | None) -> None:
    if expected is not None and job.version != expected:
        raise version_conflict(job.version)


def _bump_version(ctx: TeamContext, job: SyncJob, expected: int) -> None:
    """Compare-and-set the version in one statement so concurrent saves cannot both win."""
    result = ctx.db.execute(
        update(SyncJob)
        .where(SyncJob.id == job.id, SyncJob.version == expected)
        .values(version=expected + 1)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        current = ctx.db.scalar(select(SyncJob.version).where(SyncJob.id == job.id))
        raise version_conflict(current or 0)
    set_committed_value(job, "version", expected + 1)


def save_job(
    ctx: TeamContext, job: SyncJob | None, data: JobIn, expected_version: int | None = None
) -> tuple[SyncJob, bool]:
    """Create or replace a job. Returns (job, revision_created).

    Replacing requires ``expected_version`` (optimistic concurrency, design §15).
    """
    if job is not None:
        if expected_version is None:
            raise ValueError("expected_version is required when replacing a job")
        check_version(job, expected_version)
    # Serialized with team deletion (design §4.3): a deleted team gets no job back.
    if not platform.lock_live(ctx.db, Team, ctx.team_id):
        raise not_found("team")
    paths = _validate(ctx, data)
    creating = job is None
    if job is None:
        job = SyncJob(team_id=ctx.team_id)
        ctx.db.add(job)
    before = (
        None
        if creating
        else {
            "name": job.name,
            "enabled": job.enabled,
            "revision": current_revision_number(ctx, job),
        }
    )
    was_enabled = job.enabled
    old_poll = None if creating else job.poll_interval
    old_reconcile = None if creating else job.reconcile_interval
    job.name = data.name
    job.mode = data.mode
    job.mirror_namespaces = (
        list(data.mirror_namespaces or DEFAULT_MIRROR_NAMESPACES) if data.mode == "mirror" else []
    )
    job.enabled = data.enabled
    job.timeout = data.timeout_seconds
    job.poll_interval = data.poll_interval_seconds
    job.reconcile_interval = data.reconcile_interval_seconds
    _schedule(job, old_poll, old_reconcile)
    ctx.db.flush()
    _sync_children(ctx, job, data, paths)

    snapshot = build_snapshot(ctx, job)
    digest = content_hash(snapshot)
    current = ctx.db.get(JobConfigRevision, job.current_revision_id or "")
    created = current is None or current.content_hash != digest
    resync = False
    if created:
        number = (
            ctx.db.scalar(
                select(func.max(JobConfigRevision.number)).where(JobConfigRevision.job_id == job.id)
            )
            or 0
        ) + 1
        revision = JobConfigRevision(
            job_id=job.id,
            number=number,
            content_hash=digest,
            snapshot=snapshot,
            created_by=ctx.user.id,
        )
        ctx.db.add(revision)
        ctx.db.flush()
        job.current_revision_id = revision.id
        resync = current is not None and _sync_content(current.snapshot) != _sync_content(snapshot)

    if was_enabled and not job.enabled:
        run_service.cancel_queued_runs(ctx.db, job, "job disabled")
    if resync:
        # What is synced where has changed and has not been applied to what the source
        # holds (design §9.5). A polled job is probed again at once, with no fingerprint
        # to match.
        job.source_fingerprint = None
        if job.poll_interval is not None:
            job.next_probe_at = utcnow()
    # No probe will pick up a job that is not polled: the save that leaves it enabled
    # with a configuration never synced in full queues the run itself.
    left_to_itself = creating or resync or not was_enabled or old_poll is not None
    if (
        left_to_itself
        and job.enabled
        and job.poll_interval is None
        and job.source_fingerprint is None
    ):
        run_service.trigger(
            ctx.db,
            job,
            "config",
            actor_user_id=ctx.user.id,
            detail="configuration changed" if resync else "configuration not synced yet",
        )
    after = {
        "name": job.name,
        "enabled": job.enabled,
        "revision": current_revision_number(ctx, job),
    }
    if not creating and before != after and expected_version is not None:
        _bump_version(ctx, job, expected_version)
    if before != after:
        audit.record(
            ctx.db,
            "job.create" if creating else "job.update",
            "sync_job",
            job.id,
            actor_user_id=ctx.user.id,
            team_id=ctx.team_id,
            before=before,
            after=after,
        )
    return job, created


def forget_source_state(db: Session, credential_id: str) -> None:
    """Make polling sync the jobs using a credential again (design §9.5).

    What failed to authenticate was recorded as dealt with; with the credential mended
    it no longer is, and the source need not change for the next probe to say so.
    """
    db.execute(
        update(SyncJob)
        .where(
            SyncJob.id.in_(select(JobRemote.job_id).where(JobRemote.credential_id == credential_id))
        )
        .values(source_fingerprint=None)
        .execution_options(synchronize_session=False)
    )


def _schedule(job: SyncJob, old_poll: int | None, old_reconcile: int | None) -> None:
    """Turning polling or reconcile on, or changing its interval, restarts its
    schedule; turning it off clears it (design §9.5)."""
    now = utcnow()
    if job.poll_interval is None:
        job.next_probe_at = None
        job.probe_error_code = job.probe_error_message = None
    elif job.poll_interval != old_poll:
        job.next_probe_at = now  # a new job has no fingerprint: its first probe syncs
    if job.reconcile_interval is None:
        job.next_reconcile_at = None
    elif job.reconcile_interval != old_reconcile:
        job.next_reconcile_at = now + timedelta(seconds=job.reconcile_interval)


def delete_job(ctx: TeamContext, job: SyncJob, expected_version: int | None = None) -> None:
    check_version(job, expected_version)
    job.deleted_at = utcnow()
    run_service.cancel_queued_runs(ctx.db, job, "job deleted")
    from code_syncer.server.services import webhooks

    webhooks.delete_for_job(ctx.db, job.id)
    audit.record(
        ctx.db,
        "job.delete",
        "sync_job",
        job.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        before={"name": job.name},
    )


def current_revision_number(ctx: TeamContext, job: SyncJob) -> int | None:
    if not job.current_revision_id:
        return None
    rev = ctx.db.get(JobConfigRevision, job.current_revision_id)
    return None if rev is None else rev.number


def job_out(ctx: TeamContext, job: SyncJob) -> JobOut:
    return jobs_out(ctx, [job])[0]


def jobs_out(ctx: TeamContext, jobs: Sequence[SyncJob]) -> list[JobOut]:
    """Output form of several jobs, loading their children in one query per table."""
    ids = [j.id for j in jobs]
    remotes: dict[str, list[JobRemote]] = {i: [] for i in ids}
    for remote in ctx.db.scalars(
        select(JobRemote)
        .where(JobRemote.job_id.in_(ids), JobRemote.deleted_at.is_(None))
        .order_by(JobRemote.role.desc(), JobRemote.name)
    ):
        remotes[remote.job_id].append(remote)
    rules: dict[str, list[SyncRule]] = {i: [] for i in ids}
    for rule in ctx.db.scalars(
        select(SyncRule)
        .where(SyncRule.job_id.in_(ids), SyncRule.deleted_at.is_(None))
        .order_by(SyncRule.position)
    ):
        rules[rule.job_id].append(rule)
    revision_ids = [j.current_revision_id for j in jobs if j.current_revision_id]
    revisions = {
        row.id: row.number
        for row in ctx.db.execute(
            select(JobConfigRevision.id, JobConfigRevision.number).where(
                JobConfigRevision.id.in_(revision_ids)
            )
        )
    }
    return [
        _job_out(job, remotes[job.id], rules[job.id], revisions.get(job.current_revision_id or ""))
        for job in jobs
    ]


def _job_out(
    job: SyncJob, remotes: list[JobRemote], rules: list[SyncRule], revision: int | None
) -> JobOut:
    names = {e.id: e.name for e in remotes}
    return JobOut(
        id=job.id,
        name=job.name,
        version=job.version,
        mode=job.mode,
        mirror_namespaces=list(job.mirror_namespaces),
        enabled=job.enabled,
        timeout_seconds=job.timeout,
        poll_interval_seconds=job.poll_interval,
        reconcile_interval_seconds=job.reconcile_interval,
        health=job.health,
        current_revision=revision,
        next_probe_at=job.next_probe_at,
        last_probe_at=job.last_probe_at,
        probe_error=(
            ProbeErrorOut(code=job.probe_error_code, message=job.probe_error_message or "")
            if job.probe_error_code
            else None
        ),
        next_reconcile_at=job.next_reconcile_at,
        remotes=[RemoteOut.model_validate(e) for e in remotes],
        rules=[
            RuleOut(
                id=r.id,
                position=r.position,
                source_pattern=r.source_pattern,
                target_pattern=r.target_pattern,
                excludes=list(r.excludes),
                non_ff=r.non_ff,  # type: ignore[arg-type]
                prune=r.prune,
                target_remote_ids=r.target_remote_ids,
                targets=None
                if r.target_remote_ids is None
                else [names.get(i, i) for i in r.target_remote_ids],
            )
            for r in rules
        ],
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


def rules_from_snapshot(snapshot: dict[str, Any]) -> list[RuleSpec]:
    """Effective rules of a revision; mirror mode expands to its preset (design §7.4)."""
    if snapshot["mode"] == "mirror":
        return [
            RuleSpec(
                key=r.key,
                source_pattern=r.source.text,
                target_pattern=r.target.text,
                non_ff=r.non_ff,
                prune=r.prune,
            )
            for r in mirror_rules(snapshot["mirror_namespaces"] or DEFAULT_MIRROR_NAMESPACES)
        ]
    return [
        RuleSpec(
            key=r["id"],
            source_pattern=r["source_pattern"],
            target_pattern=r["target_pattern"],
            excludes=r["excludes"],
            non_ff=r["non_ff"],
            prune=r["prune"],
            targets=r["target_remote_ids"],
        )
        for r in sorted(snapshot["rules"], key=lambda r: int(r["position"]))
    ]
