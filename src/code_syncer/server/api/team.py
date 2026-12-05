"""Team-level API. Every handler goes through TeamContext (design §5.2)."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.exc import IntegrityError

from code_syncer.core.outcome import RunStatus
from code_syncer.core.plan import CHANGE_ACTIONS, ItemStatus
from code_syncer.core.refs import is_valid_ref_name
from code_syncer.server import audit
from code_syncer.server.deps import Ctx, LogsDep, VaultDep
from code_syncer.server.errors import ApiError, conflict, not_found, unprocessable
from code_syncer.server.models import (
    Credential,
    GitServer,
    JobConfigRevision,
    JobRemote,
    RefResult,
    RefState,
    Run,
    RunTrigger,
    SyncJob,
    new_id,
    utcnow,
)
from code_syncer.server.schemas import (
    BatchSyncIn,
    BatchSyncOut,
    ChangeOut,
    CredentialIn,
    CredentialOut,
    CredentialUpdate,
    GitServerOut,
    JobIn,
    JobOut,
    JobSaveOut,
    Page,
    RefResultOut,
    RefStateOut,
    RevisionDetailOut,
    RevisionOut,
    RunDetailOut,
    RunOut,
    SyncIn,
    SyncOut,
    TriggerOut,
)
from code_syncer.server.services import jobs as job_service
from code_syncer.server.services import runs as run_service
from code_syncer.server.team_scope import Role, TeamContext

router = APIRouter(prefix="/api/v1/teams/{team}", tags=["team"])

Limit = Annotated[int, Query(ge=1, le=500)]


def _encode_cursor(created_at: datetime, row_id: str) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{row_id}".encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        stamp, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
        return datetime.fromisoformat(stamp), row_id
    except ValueError as exc:
        raise unprocessable("invalid cursor") from exc


def _encode_keys(*values: str) -> str:
    """Opaque keyset cursor over several string columns."""
    return base64.urlsafe_b64encode(json.dumps(values).encode()).decode()


def _decode_keys(cursor: str, count: int) -> list[str]:
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except ValueError as exc:
        raise unprocessable("invalid cursor") from exc
    if not isinstance(values, list) or len(values) != count:
        raise unprocessable("invalid cursor")
    return [str(v) for v in values]


# ---- git servers ----------------------------------------------------------


@router.get("/git-servers")
def list_git_servers(ctx: Ctx) -> Page[GitServerOut]:
    # Access levels are enforced from M2 (REQ-SRV-04); M1 lists every server.
    rows = ctx.db.scalars(
        select(GitServer).where(GitServer.deleted_at.is_(None)).order_by(GitServer.name)
    )
    return Page(items=[GitServerOut.model_validate(s) for s in rows])


# ---- credentials ----------------------------------------------------------


def _credential_audit(cred: Credential) -> dict[str, object]:
    return {
        "name": cred.name,
        "kind": cred.kind,
        "git_server_id": cred.git_server_id,
        "username": cred.username,
        "secret": "***",
    }


@router.get("/credentials")
def list_credentials(ctx: Ctx) -> Page[CredentialOut]:
    rows = ctx.db.scalars(ctx.select(Credential).order_by(Credential.name))
    return Page(items=[CredentialOut.model_validate(c) for c in rows])


@router.get("/credentials/{credential_id}")
def get_credential(credential_id: str, ctx: Ctx) -> CredentialOut:
    return CredentialOut.model_validate(ctx.get(Credential, credential_id, "credential"))


@router.post("/credentials", status_code=201)
def create_credential(body: CredentialIn, ctx: Ctx, vault: VaultDep) -> CredentialOut:
    ctx.require(Role.MAINTAINER)
    server = ctx.db.get(GitServer, body.git_server_id)
    if server is None or server.deleted_at is not None:
        raise unprocessable("unknown git server")
    if body.kind not in job_service.SUPPORTED_CREDENTIAL_KINDS:
        raise unprocessable(f"credential kind {body.kind} is not supported yet")
    cred = Credential(
        id=new_id(),
        team_id=ctx.team_id,
        git_server_id=server.id,
        name=body.name,
        kind=body.kind,
        username=body.username,
        expires_at=body.expires_at,
    )
    cred.secret_ciphertext, cred.key_version = vault.encrypt(body.secret, f"credential:{cred.id}")
    ctx.db.add(cred)
    try:
        ctx.db.flush()
    except IntegrityError as exc:
        ctx.db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", "credential name already used") from exc
    audit.record(
        ctx.db,
        "credential.create",
        "credential",
        cred.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        after=_credential_audit(cred),
    )
    ctx.db.commit()
    return CredentialOut.model_validate(cred)


@router.patch("/credentials/{credential_id}")
def update_credential(
    credential_id: str, body: CredentialUpdate, ctx: Ctx, vault: VaultDep
) -> CredentialOut:
    ctx.require(Role.MAINTAINER)
    cred = ctx.get(Credential, credential_id, "credential")
    before = _credential_audit(cred)
    fields = body.model_dump(exclude_unset=True)
    if "name" in fields and body.name:
        cred.name = body.name
    if "username" in fields and body.username is not None:
        cred.username = body.username
    if "expires_at" in fields:
        cred.expires_at = body.expires_at
    if body.secret is not None:
        cred.secret_ciphertext, cred.key_version = vault.encrypt(
            body.secret, f"credential:{cred.id}"
        )
        cred.status, cred.last_error = "unknown", None
    try:
        ctx.db.flush()
    except IntegrityError as exc:
        ctx.db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", "credential name already used") from exc
    after = _credential_audit(cred)
    if body.secret is not None:
        after["secret"] = "*** (changed)"  # noqa: S105 - masked marker
    audit.record(
        ctx.db,
        "credential.update",
        "credential",
        cred.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        before=before,
        after=after,
    )
    ctx.db.commit()
    return CredentialOut.model_validate(cred)


@router.delete("/credentials/{credential_id}", status_code=204)
def delete_credential(credential_id: str, ctx: Ctx) -> None:
    ctx.require(Role.MAINTAINER)
    cred = ctx.get(Credential, credential_id, "credential")
    in_use = ctx.db.scalars(
        select(JobRemote.id)
        .join(SyncJob, SyncJob.id == JobRemote.job_id)
        .where(
            JobRemote.credential_id == cred.id,
            JobRemote.deleted_at.is_(None),
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
        )
    ).first()
    if in_use is not None:
        raise unprocessable("credential is used by an enabled job")
    cred.deleted_at = utcnow()
    audit.record(
        ctx.db,
        "credential.delete",
        "credential",
        cred.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        before=_credential_audit(cred),
    )
    ctx.db.commit()


# ---- jobs -----------------------------------------------------------------


@router.get("/jobs")
def list_jobs(ctx: Ctx) -> Page[JobOut]:
    rows = list(ctx.db.scalars(ctx.select(SyncJob).order_by(SyncJob.name)))
    return Page(items=job_service.jobs_out(ctx, rows))


_IF_MATCH = re.compile(r'\s*"(\d+)"\s*')


def _expected_version(request: Request, *, required: bool) -> int | None:
    """Parse ``If-Match: "<version>"`` (design §15)."""
    raw = request.headers.get("If-Match")
    if raw is None:
        if required:
            raise ApiError(
                428, "PRECONDITION_REQUIRED", 'send If-Match: "<version>" from the job you edited'
            )
        return None
    match = _IF_MATCH.fullmatch(raw)
    if match is None:
        raise ApiError(428, "PRECONDITION_REQUIRED", 'If-Match must be "<version>"')
    return int(match.group(1))


def _set_etag(response: Response, job: SyncJob) -> None:
    response.headers["ETag"] = f'"{job.version}"'


@router.post("/jobs", status_code=201)
def create_job(body: JobIn, ctx: Ctx, response: Response) -> JobSaveOut:
    ctx.require(Role.MAINTAINER)
    try:
        job, created = job_service.save_job(ctx, None, body)
        ctx.db.flush()
    except IntegrityError as exc:
        ctx.db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", "job name already used") from exc
    ctx.db.commit()
    _set_etag(response, job)
    return JobSaveOut(job=job_service.job_out(ctx, job), revision_created=created)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, ctx: Ctx, response: Response) -> JobOut:
    job = ctx.get(SyncJob, job_id, "job")
    _set_etag(response, job)
    return job_service.job_out(ctx, job)


@router.put("/jobs/{job_id}")
def update_job(
    job_id: str, body: JobIn, ctx: Ctx, request: Request, response: Response
) -> JobSaveOut:
    ctx.require(Role.MAINTAINER)
    job = ctx.get(SyncJob, job_id, "job")
    expected = _expected_version(request, required=True)
    try:
        job, created = job_service.save_job(ctx, job, body, expected)
        ctx.db.flush()
    except IntegrityError as exc:
        ctx.db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", "job name already used") from exc
    ctx.db.commit()
    _set_etag(response, job)
    return JobSaveOut(job=job_service.job_out(ctx, job), revision_created=created)


@router.delete("/jobs/{job_id}", status_code=204)
def delete_job(job_id: str, ctx: Ctx, request: Request) -> None:
    ctx.require(Role.MAINTAINER)
    job = ctx.get(SyncJob, job_id, "job")
    job_service.delete_job(ctx, job, _expected_version(request, required=False))
    ctx.db.commit()


def _revision_out(rev: JobConfigRevision) -> RevisionOut:
    return RevisionOut(
        number=rev.number,
        content_hash=rev.content_hash,
        created_by=rev.created_by,
        created_at=rev.created_at,
    )


@router.get("/jobs/{job_id}/revisions")
def list_revisions(job_id: str, ctx: Ctx) -> Page[RevisionOut]:
    job = ctx.get(SyncJob, job_id, "job")
    rows = ctx.db.scalars(
        select(JobConfigRevision)
        .where(JobConfigRevision.job_id == job.id)
        .order_by(JobConfigRevision.number.desc())
    )
    return Page(items=[_revision_out(r) for r in rows])


@router.get("/jobs/{job_id}/revisions/{number}")
def get_revision(job_id: str, number: int, ctx: Ctx) -> RevisionDetailOut:
    job = ctx.get(SyncJob, job_id, "job")
    rev = ctx.db.scalars(
        select(JobConfigRevision).where(
            JobConfigRevision.job_id == job.id, JobConfigRevision.number == number
        )
    ).first()
    if rev is None:
        raise not_found("revision")
    return RevisionDetailOut(**_revision_out(rev).model_dump(), snapshot=rev.snapshot)


# ---- triggers -------------------------------------------------------------


def _check_refs(refs: list[str] | None) -> None:
    bad = [r for r in refs or [] if not is_valid_ref_name(r)]
    if bad:
        raise unprocessable("refs must be full, valid ref names", refs=bad)


def _manual_trigger(ctx: TeamContext, job: SyncJob, refs: list[str] | None) -> SyncOut:
    try:
        run, merged = run_service.trigger(
            ctx.db, job, "manual", actor_user_id=ctx.user.id, refs=refs
        )
    except run_service.JobNotRunnable as exc:
        raise conflict("JOB_DISABLED", f"job {job.name} is disabled") from exc
    audit.record(
        ctx.db,
        "run.trigger",
        "run",
        run.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        after={"job_id": job.id, "refs": refs},
    )
    return SyncOut(run_id=run.id, merged=merged)


@router.post("/jobs/{job_id}/sync", status_code=202)
def sync_job(job_id: str, body: SyncIn, ctx: Ctx) -> SyncOut:
    ctx.require(Role.OPERATOR)
    _check_refs(body.refs)
    out = _manual_trigger(ctx, ctx.get(SyncJob, job_id, "job"), body.refs)
    ctx.db.commit()
    return out


@router.post("/sync", status_code=202)
def sync_jobs(body: BatchSyncIn, ctx: Ctx) -> BatchSyncOut:
    ctx.require(Role.OPERATOR)
    _check_refs(body.refs)
    jobs = [ctx.get(SyncJob, job_id, "job") for job_id in dict.fromkeys(body.job_ids)]
    # Each trigger locks its job's queued run until commit; a fixed order keeps two
    # concurrent batches from waiting on each other.
    queued = {
        job.id: _manual_trigger(ctx, job, body.refs) for job in sorted(jobs, key=lambda j: j.id)
    }
    out = BatchSyncOut(runs=[queued[job.id] for job in jobs])
    ctx.db.commit()
    return out


# ---- runs -----------------------------------------------------------------


def _run_out(ctx: TeamContext, run: Run) -> RunOut:
    out = RunOut.model_validate(run)
    if run.config_revision_id:
        rev = ctx.db.get(JobConfigRevision, run.config_revision_id)
        out.config_revision = rev.number if rev else None
    return out


@router.get("/runs")
def list_runs(
    ctx: Ctx, job_id: str | None = None, limit: Limit = 50, cursor: str | None = None
) -> Page[RunOut]:
    stmt = ctx.select(Run)
    if job_id:
        stmt = stmt.where(Run.job_id == job_id)
    if cursor:
        stamp, row_id = _decode_cursor(cursor)
        stmt = stmt.where(
            or_(Run.created_at < stamp, and_(Run.created_at == stamp, Run.id < row_id))
        )
    rows = list(
        ctx.db.scalars(stmt.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1))
    )
    next_cursor = (
        _encode_cursor(rows[limit - 1].created_at, rows[limit - 1].id)
        if len(rows) > limit
        else None
    )
    return Page(items=[_run_out(ctx, r) for r in rows[:limit]], next_cursor=next_cursor)


@router.get("/runs/{run_id}")
def get_run(run_id: str, ctx: Ctx) -> RunDetailOut:
    run = ctx.get(Run, run_id, "run")
    triggers = ctx.db.scalars(
        select(RunTrigger).where(RunTrigger.run_id == run.id).order_by(RunTrigger.created_at)
    )
    return RunDetailOut(
        **_run_out(ctx, run).model_dump(), triggers=[TriggerOut.model_validate(t) for t in triggers]
    )


@router.get("/runs/{run_id}/results")
def get_run_results(
    run_id: str, ctx: Ctx, limit: Limit = 200, cursor: str | None = None
) -> Page[RefResultOut]:
    """History rows of one run, ``noop`` included (REQ-AUD-02), keyset-paged."""
    run = ctx.get(Run, run_id, "run")
    order = (RefResult.target_remote_id, RefResult.target_ref, RefResult.id)
    stmt = select(RefResult).where(RefResult.run_id == run.id)
    if cursor:
        stmt = stmt.where(tuple_(*order) > tuple_(*_decode_keys(cursor, 3)))
    rows = list(ctx.db.scalars(stmt.order_by(*order).limit(limit + 1)))
    last = rows[limit - 1] if len(rows) > limit else None
    return Page(
        items=[RefResultOut.model_validate(r) for r in rows[:limit]],
        next_cursor=_encode_keys(last.target_remote_id, last.target_ref, last.id) if last else None,
    )


@router.get("/jobs/{job_id}/refs")
def list_ref_states(
    job_id: str,
    ctx: Ctx,
    target_remote_id: str | None = None,
    status: str | None = None,
    limit: Limit = 200,
    cursor: str | None = None,
) -> Page[RefStateOut]:
    """Latest state of every target ref of a job (REQ-AUD-08, design §14.4)."""
    job = ctx.get(SyncJob, job_id, "job")
    order = (RefState.target_remote_id, RefState.target_ref)
    stmt = select(RefState).where(RefState.job_id == job.id)
    if target_remote_id:
        stmt = stmt.where(RefState.target_remote_id == target_remote_id)
    if status:
        stmt = stmt.where(RefState.status == status)
    if cursor:
        stmt = stmt.where(tuple_(*order) > tuple_(*_decode_keys(cursor, 2)))
    rows = list(ctx.db.scalars(stmt.order_by(*order).limit(limit + 1)))
    last = rows[limit - 1] if len(rows) > limit else None
    return Page(
        items=[RefStateOut.model_validate(r) for r in rows[:limit]],
        next_cursor=_encode_keys(last.target_remote_id, last.target_ref) if last else None,
    )


@router.get("/runs/{run_id}/log", response_class=PlainTextResponse)
def get_run_log(run_id: str, ctx: Ctx, logs: LogsDep) -> str:
    return logs.read(ctx.get(Run, run_id, "run").log_path)


@router.post("/runs/{run_id}/cancel", status_code=202)
def cancel_run(run_id: str, ctx: Ctx) -> RunOut:
    ctx.require(Role.OPERATOR)
    run = ctx.get(Run, run_id, "run")
    run_service.cancel(ctx.db, run)
    audit.record(
        ctx.db, "run.cancel", "run", run.id, actor_user_id=ctx.user.id, team_id=ctx.team_id
    )
    ctx.db.commit()
    return _run_out(ctx, run)


@router.get("/changes")
def list_changes(
    ctx: Ctx,
    job_id: str | None = None,
    target_ref: str | None = None,
    limit: Limit = 100,
    cursor: str | None = None,
) -> Page[ChangeOut]:
    """Change history: successful ref changes (REQ-AUD-03, design §4.3)."""
    stmt = (
        select(RefResult, Run)
        .join(Run, Run.id == RefResult.run_id)
        .where(
            Run.team_id == ctx.team_id,
            RefResult.status == ItemStatus.SUCCESS,
            RefResult.action.in_([a.value for a in CHANGE_ACTIONS]),
            Run.status != RunStatus.QUEUED,
        )
    )
    if job_id:
        stmt = stmt.where(Run.job_id == job_id)
    if target_ref:
        stmt = stmt.where(RefResult.target_ref == target_ref)
    if cursor:
        stamp, row_id = _decode_cursor(cursor)
        stmt = stmt.where(
            or_(Run.finished_at < stamp, and_(Run.finished_at == stamp, RefResult.id < row_id))
        )
    rows = ctx.db.execute(
        stmt.order_by(Run.finished_at.desc(), RefResult.id.desc()).limit(limit + 1)
    ).all()
    next_cursor = None
    if len(rows) > limit:
        last_result, last_run = rows[limit - 1]
        if last_run.finished_at is not None:  # results exist only for finished runs
            next_cursor = _encode_cursor(last_run.finished_at, last_result.id)
    return Page(
        next_cursor=next_cursor,
        items=[
            ChangeOut(
                **RefResultOut.model_validate(r).model_dump(),
                run_id=run.id,
                job_id=run.job_id,
                finished_at=run.finished_at,
            )
            for r, run in rows[:limit]
        ],
    )
