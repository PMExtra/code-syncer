"""Team-level API. Every handler goes through TeamContext (design §5.2)."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import AwareDatetime
from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.exc import IntegrityError

from code_syncer.core import ssh
from code_syncer.core.outcome import RunStatus
from code_syncer.core.plan import CHANGE_ACTIONS, ItemStatus
from code_syncer.core.policy import Access
from code_syncer.core.protocol import TokenInfo
from code_syncer.core.providers import api_capable
from code_syncer.core.refs import is_valid_ref_name
from code_syncer.server import audit
from code_syncer.server.config import Settings
from code_syncer.server.deps import Ctx, LogsDep, SettingsDep, VaultDep
from code_syncer.server.errors import ApiError, conflict, not_found, unprocessable
from code_syncer.server.models import (
    AuditLog,
    Credential,
    GitServer,
    JobConfigRevision,
    JobRemote,
    RefResult,
    RefState,
    Run,
    RunTrigger,
    SyncJob,
    Webhook,
    new_id,
    utcnow,
)
from code_syncer.server.paging import decode_cursor, decode_keys, encode_cursor, encode_keys
from code_syncer.server.schemas import (
    AuditLogOut,
    BatchSyncIn,
    BatchSyncOut,
    ChangeOut,
    CredentialIn,
    CredentialOut,
    CredentialUpdate,
    InspectionIn,
    InspectionOut,
    JobIn,
    JobOut,
    JobSaveOut,
    MemberIn,
    MemberOut,
    Page,
    QueueReason,
    RefResultOut,
    RefStateOut,
    RevisionDetailOut,
    RevisionOut,
    RunDetailOut,
    RunOut,
    SyncIn,
    SyncOut,
    TeamGitServerOut,
    TokenInfoOut,
    TriggerOut,
    WebhookIn,
    WebhookOut,
    WebhookSecretOut,
)
from code_syncer.server.services import (
    audit_query,
    credential_events,
    platform,
    policy,
    worker_ops,
)
from code_syncer.server.services import inspections as inspection_service
from code_syncer.server.services import jobs as job_service
from code_syncer.server.services import members as member_service
from code_syncer.server.services import runs as run_service
from code_syncer.server.services import webhooks as webhook_service
from code_syncer.server.services.audit_query import AuditFilter
from code_syncer.server.team_scope import Role, TeamContext

router = APIRouter(prefix="/api/v1/teams/{team}", tags=["team"])

Limit = Annotated[int, Query(ge=1, le=500)]


# ---- members (design §5.1) -------------------------------------------------


@router.get("/members")
def list_members(ctx: Ctx) -> Page[MemberOut]:
    return Page(items=member_service.list_members(ctx.db, ctx.team))


@router.put("/members")
def set_member(body: MemberIn, ctx: Ctx) -> MemberOut:
    ctx.require(Role.OWNER)
    out = member_service.set_member(
        ctx.db, ctx.team, body.username, body.role, actor_user_id=ctx.user.id, keep_owner=True
    )
    ctx.db.commit()
    return out


@router.delete("/members/{user_id}", status_code=204)
def remove_member(user_id: str, ctx: Ctx) -> None:
    ctx.require(Role.OWNER)
    member_service.remove_member(
        ctx.db, ctx.team, user_id, actor_user_id=ctx.user.id, keep_owner=True
    )
    ctx.db.commit()


# ---- git servers ----------------------------------------------------------


@router.get("/git-servers")
def list_git_servers(ctx: Ctx) -> Page[TeamGitServerOut]:
    """Servers this team may see, each with its access level (design §5.3)."""
    rows = list(
        ctx.db.scalars(
            select(GitServer).where(GitServer.deleted_at.is_(None)).order_by(GitServer.name)
        )
    )
    access = policy.team_access(ctx.db, ctx.team_id, rows)
    return Page(
        items=[
            TeamGitServerOut(
                id=s.id,
                name=s.name,
                provider=s.provider,
                http_url=s.http_url,
                ssh_url=s.ssh_url,
                zone_id=s.zone_id,
                access=access[s.id].label,  # type: ignore[arg-type]
                api_capable=api_capable(s.provider),
            )
            for s in rows
            if access[s.id] > Access.HIDDEN
        ]
    )


# ---- credentials ----------------------------------------------------------


def _credential_audit(cred: Credential) -> dict[str, object]:
    return {
        "name": cred.name,
        "kind": cred.kind,
        "git_server_id": cred.git_server_id,
        "username": cred.username,
        "api_enabled": cred.api_enabled,
        "expires_at": cred.expires_at.isoformat() if cred.expires_at else None,
        "expiry_reminder_enabled": cred.expiry_reminder_enabled,
        "reminder_days": cred.reminder_days,
        "secret": "***",
    }


def _ssh_public_key(kind: str, secret: str) -> str | None:
    """An SSH key must be usable as given: no passphrase (ADR-0022, design §8.9)."""
    if kind != "ssh_key":
        return None
    try:
        return ssh.public_key(secret)
    except ssh.SshError as exc:
        raise ApiError(422, exc.code, str(exc)) from exc


def _ssh_secret(kind: str, secret: str) -> str:
    """SSH keys are kept with LF line endings, which ssh needs (design §8.9)."""
    return ssh.normalize_key(secret) if kind == "ssh_key" else secret


def _check_ssh_user(kind: str, username: str | None) -> None:
    if kind == "ssh_key" and username and not ssh.valid_user(username):
        raise unprocessable(f"invalid SSH login user {username!r} (design §8.9)")


def _credentials_out(ctx: TeamContext, creds: list[Credential]) -> list[CredentialOut]:
    servers = ctx.db.scalars(
        select(GitServer).where(GitServer.id.in_({c.git_server_id for c in creds}))
    )
    access = policy.team_access(ctx.db, ctx.team_id, servers)
    out = []
    for cred in creds:
        item = CredentialOut.model_validate(cred)
        item.usable = access.get(cred.git_server_id, Access.HIDDEN) >= Access.READ
        if cred.ssh_public_key:
            item.ssh_fingerprint = ssh.public_key_fingerprint(cred.ssh_public_key)
        out.append(item)
    return out


@router.get("/credentials")
def list_credentials(ctx: Ctx) -> Page[CredentialOut]:
    rows = list(ctx.db.scalars(ctx.select(Credential).order_by(Credential.name)))
    return Page(items=_credentials_out(ctx, rows))


@router.get("/credentials/{credential_id}")
def get_credential(credential_id: str, ctx: Ctx) -> CredentialOut:
    return _credentials_out(ctx, [ctx.get(Credential, credential_id, "credential")])[0]


@router.post("/credentials", status_code=201)
def create_credential(body: CredentialIn, ctx: Ctx, vault: VaultDep) -> CredentialOut:
    ctx.require(Role.MAINTAINER)
    # Locked so that the server cannot be deleted before this credential commits.
    server = (
        ctx.db.get(GitServer, body.git_server_id)
        if platform.lock_live(ctx.db, GitServer, body.git_server_id)
        else None
    )
    level = (
        policy.team_access(ctx.db, ctx.team_id, [server]).get(server.id, Access.HIDDEN)
        if server is not None
        else Access.HIDDEN
    )
    if level == Access.HIDDEN:
        raise unprocessable("unknown git server")  # hidden looks absent (ADR-0019)
    if level < Access.READ:
        raise unprocessable(f"the team has {level.label} access to this git server; read needed")
    if body.kind not in job_service.SUPPORTED_CREDENTIAL_KINDS:
        raise unprocessable(f"credential kind {body.kind} is not supported yet")
    assert server is not None  # noqa: S101 - hidden servers were refused above
    if not job_service.has_transport(server, body.kind):
        what = "an SSH URL and host keys" if body.kind == "ssh_key" else "an HTTP(S) URL"
        raise unprocessable(f"this credential needs {what} on the git server (design §8.9)")
    public = _ssh_public_key(body.kind, body.secret)
    _check_ssh_user(body.kind, body.username)
    cred = Credential(
        id=new_id(),
        team_id=ctx.team_id,
        git_server_id=body.git_server_id,
        name=body.name,
        kind=body.kind,
        username=body.username,
        expires_at=body.expires_at,
        expiry_reminder_enabled=body.expiry_reminder_enabled,
        reminder_days=body.reminder_days,
        ssh_public_key=public,
    )
    if body.api_enabled:
        token = inspection_service.api_proof(
            ctx, body.inspection_id, server, body.kind, secret=body.secret
        )
        _enable_api(cred, token, body.expires_at is not None)
    asked = "expiry_reminder_enabled" in body.model_fields_set
    _check_reminder(cred, asked=body.expiry_reminder_enabled if asked else None)
    cred.secret_ciphertext, cred.key_version = vault.encrypt(
        _ssh_secret(cred.kind, body.secret), f"credential:{cred.id}"
    )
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
    return _credentials_out(ctx, [cred])[0]


@router.patch("/credentials/{credential_id}")
def update_credential(
    credential_id: str, body: CredentialUpdate, ctx: Ctx, vault: VaultDep
) -> CredentialOut:
    ctx.require(Role.MAINTAINER)
    cred = ctx.get(Credential, credential_id, "credential")
    # Locked and re-read, server first as an admin's provider change does: neither the
    # token nor the server's platform may change between the proof check below and
    # this save's commit (design §11.1).
    server = (
        ctx.db.get(GitServer, cred.git_server_id)
        if platform.lock_live(ctx.db, GitServer, cred.git_server_id)
        else None
    )
    if server is None or not platform.lock_live(ctx.db, Credential, cred.id):
        raise not_found("credential")
    ctx.db.refresh(server)
    ctx.db.refresh(cred)
    before = _credential_audit(cred)
    public = _ssh_public_key(cred.kind, body.secret) if body.secret is not None else None
    _check_ssh_user(cred.kind, body.username)
    if cred.api_enabled and not api_capable(server.provider):
        cred.api_enabled = False  # the server lost its API (design §11.1)
    fields = body.model_dump(exclude_unset=True)
    reauth = username_changed = False
    # Turning API integration on, or changing the token it uses, needs an inspection of
    # that token; checked before anything changes (ADR-0020, design §11.1).
    enabled = body.api_enabled if body.api_enabled is not None else cred.api_enabled
    token = None
    if enabled and (not cred.api_enabled or body.secret is not None):
        token = inspection_service.api_proof(
            ctx,
            body.inspection_id,
            server,
            cred.kind,
            secret=body.secret,
            credential=None if body.secret is not None else cred,
        )
    if enabled and "expires_at" in fields:
        raise unprocessable("the expiry comes from the platform while API integration is on")
    if body.api_enabled is False:
        cred.api_enabled = False  # the expiry stays, for the user to keep up from now on
    if "name" in fields and body.name:
        cred.name = body.name
    if "username" in fields and body.username is not None and body.username != cred.username:
        cred.username = body.username
        # In SQL: two saves at once must not lose a bump. A run or probe handed the old
        # username or secret then cannot invalidate the new one (design §8.8).
        cred.secret_version = Credential.secret_version + 1
        cred.status, cred.last_error = "unknown", None
        reauth = username_changed = True
    if "expires_at" in fields:
        cred.expires_at = body.expires_at
    if body.expiry_reminder_enabled is not None:
        cred.expiry_reminder_enabled = body.expiry_reminder_enabled
    if body.reminder_days is not None:
        cred.reminder_days = body.reminder_days
    if body.secret is not None:
        cred.secret_ciphertext, cred.key_version = vault.encrypt(
            _ssh_secret(cred.kind, body.secret), f"credential:{cred.id}"
        )
        cred.secret_version = Credential.secret_version + 1
        cred.status, cred.last_error = "unknown", None
        cred.ssh_public_key = public
        reauth = True
    if reauth:
        # What failed with the old username or secret may now go through (design §9.5).
        job_service.forget_source_state(ctx.db, cred.id)
        credential_events.cleared(ctx.db, cred.id, credential_events.INVALID)
    if token is not None:
        # The proof calls the API with the token alone: a new username has not been
        # tried with git yet, so the status stays unknown.
        _enable_api(cred, token, False, checked=not username_changed)
    _check_reminder(
        cred,
        asked=body.expiry_reminder_enabled,
        expiry_given="expires_at" in fields,
    )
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
    return _credentials_out(ctx, [cred])[0]


def _enable_api(
    cred: Credential, token: TokenInfo, expiry_given: bool, *, checked: bool = True
) -> None:
    """Turn API integration on with what the inspection found (design §11.1)."""
    if expiry_given:
        raise unprocessable("the expiry comes from the platform while API integration is on")
    cred.api_enabled = True
    cred.expires_at = inspection_service.token_expiry(token)
    cred.expiry_reminder_enabled = True  # follows the switch (design §11.2)
    if checked:
        cred.status, cred.last_error, cred.last_checked_at = "valid", None, utcnow()


def _check_reminder(cred: Credential, *, asked: bool | None, expiry_given: bool = True) -> None:
    """The expiry reminder's rules once a save has been applied (design §11.2).

    With API integration the reminder follows the switch and the inspected expiry.
    Without, an expiry is kept only for a reminder: asking for one needs a date,
    and turning it off forgets the date.
    """
    if cred.api_enabled:
        if asked is False:
            raise unprocessable("the expiry reminder follows API integration")
        cred.expiry_reminder_enabled = True
        return
    if not cred.expiry_reminder_enabled:
        if expiry_given and cred.expires_at is not None and asked is not False:
            raise unprocessable("an expiry date is kept only with the expiry reminder on")
        cred.expires_at = None
    elif cred.expires_at is None:
        if asked or expiry_given:
            raise unprocessable("the expiry reminder needs an expiry date")
        cred.expiry_reminder_enabled = False  # API integration off, no expiry known


def _inspection_out(task: inspection_service.Task) -> InspectionOut:
    report = task.report if task.status in ("succeeded", "failed") else None
    token = report.token if report is not None else None
    return InspectionOut(
        id=task.id,
        status="running" if task.status == "finishing" else task.status,  # type: ignore[arg-type]
        created_at=task.created_at,
        expires_at=task.expires_at,
        token=None
        if token is None
        else TokenInfoOut(
            name=token.name,
            active=token.active,
            expires_at=token.expires_at,
            scopes=token.scopes,
            can_rotate=inspection_service.can_rotate(token),
        ),
        connected=report.connected if report is not None else None,
        error_code=report.error_code if report is not None else None,
        error_message=report.error_message if report is not None else "",
        credential_updated=task.credential_updated,
    )


@router.post("/credential-inspections", status_code=202)
def create_inspection(body: InspectionIn, ctx: Ctx, vault: VaultDep) -> InspectionOut:
    """Inspect a token or test a connection on a worker (REQ-SRV-03/05, design §11.1)."""
    ctx.require(Role.MAINTAINER)
    task = inspection_service.create(ctx, body, vault)
    ctx.db.rollback()  # read-only: nothing of the task is stored
    return _inspection_out(task)


@router.get("/credential-inspections/{task_id}")
def get_inspection(task_id: str, ctx: Ctx) -> InspectionOut:
    ctx.require(Role.MAINTAINER)
    task = inspection_service.store.get(ctx.team_id, task_id)
    if task is None:
        raise not_found("credential inspection")
    return _inspection_out(task)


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
    credential_events.cleared(ctx.db, cred.id)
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


def _webhook_out(settings: Settings, webhook: Webhook) -> WebhookOut:
    return WebhookOut(
        provider=webhook.provider,
        url=webhook_service.url(settings, webhook),
        enabled=webhook.enabled,
        created_at=webhook.created_at,
        last_delivery_at=webhook.last_delivery_at,
        last_delivery_result=webhook.last_delivery_result,
    )


def _with_secret(settings: Settings, webhook: Webhook, secret: str) -> WebhookSecretOut:
    return WebhookSecretOut(**_webhook_out(settings, webhook).model_dump(), secret=secret)


@router.get("/jobs/{job_id}/webhook")
def get_webhook(job_id: str, ctx: Ctx, settings: SettingsDep) -> WebhookOut:
    job = ctx.get(SyncJob, job_id, "job")
    webhook = webhook_service.live_webhook(ctx.db, job.id)
    if webhook is None:
        raise not_found("webhook")
    return _webhook_out(settings, webhook)


@router.put("/jobs/{job_id}/webhook")
def save_webhook(
    job_id: str, body: WebhookIn, ctx: Ctx, settings: SettingsDep, response: Response
) -> WebhookOut | WebhookSecretOut:
    """Create the webhook (201, with its secret shown once) or switch it on or off."""
    ctx.require(Role.MAINTAINER)
    job = ctx.get(SyncJob, job_id, "job")
    webhook, secret = webhook_service.save(ctx, job, body.enabled)
    ctx.db.commit()
    if secret is None:
        return _webhook_out(settings, webhook)
    response.status_code = 201
    return _with_secret(settings, webhook, secret)


@router.post("/jobs/{job_id}/webhook/secret")
def rotate_webhook_secret(job_id: str, ctx: Ctx, settings: SettingsDep) -> WebhookSecretOut:
    ctx.require(Role.MAINTAINER)
    job = ctx.get(SyncJob, job_id, "job")
    webhook, secret = webhook_service.rotate_secret(ctx, job)
    ctx.db.commit()
    return _with_secret(settings, webhook, secret)


@router.delete("/jobs/{job_id}/webhook", status_code=204)
def delete_webhook(job_id: str, ctx: Ctx) -> None:
    ctx.require(Role.MAINTAINER)
    job = ctx.get(SyncJob, job_id, "job")
    webhook_service.delete(ctx, job)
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


def _run_out(ctx: TeamContext, run: Run, reasons: dict[str, QueueReason] | None = None) -> RunOut:
    out = RunOut.model_validate(run)
    if reasons is None:
        reasons = worker_ops.queue_reasons(ctx.db, [run])
    out.queue_reason = reasons.get(run.id)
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
        stamp, row_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(Run.created_at < stamp, and_(Run.created_at == stamp, Run.id < row_id))
        )
    rows = list(
        ctx.db.scalars(stmt.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1))
    )
    next_cursor = (
        encode_cursor(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    )
    reasons = worker_ops.queue_reasons(ctx.db, rows[:limit])
    return Page(items=[_run_out(ctx, r, reasons) for r in rows[:limit]], next_cursor=next_cursor)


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
        stmt = stmt.where(tuple_(*order) > tuple_(*decode_keys(cursor, 3)))
    rows = list(ctx.db.scalars(stmt.order_by(*order).limit(limit + 1)))
    last = rows[limit - 1] if len(rows) > limit else None
    return Page(
        items=[RefResultOut.model_validate(r) for r in rows[:limit]],
        next_cursor=encode_keys(last.target_remote_id, last.target_ref, last.id) if last else None,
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
        stmt = stmt.where(tuple_(*order) > tuple_(*decode_keys(cursor, 2)))
    rows = list(ctx.db.scalars(stmt.order_by(*order).limit(limit + 1)))
    last = rows[limit - 1] if len(rows) > limit else None
    return Page(
        items=[RefStateOut.model_validate(r) for r in rows[:limit]],
        next_cursor=encode_keys(last.target_remote_id, last.target_ref) if last else None,
    )


@router.get("/runs/{run_id}/log", response_class=PlainTextResponse)
def get_run_log(run_id: str, ctx: Ctx, logs: LogsDep) -> str:
    run = ctx.get(Run, run_id, "run")
    return logs.read(run.log_path, run.log_size)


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
        stamp, row_id = decode_cursor(cursor)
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
            next_cursor = encode_cursor(last_run.finished_at, last_result.id)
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


# ---- operation audit (REQ-AUD-04, design §14.5) ----------------------------------


@router.get("/audit-logs")
def list_audit_logs(
    ctx: Ctx,
    action: str | None = None,
    object_type: str | None = None,
    object_id: str | None = None,
    actor_user_id: str | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    limit: Limit = 100,
    cursor: str | None = None,
) -> Page[AuditLogOut]:
    ctx.require(Role.OPERATOR)
    filters = AuditFilter(action, object_type, object_id, actor_user_id, since, until)
    return audit_query.query(ctx.db, AuditLog.team_id == ctx.team_id, filters, limit, cursor)
