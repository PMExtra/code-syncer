"""Platform administration (admin only)."""

from __future__ import annotations

import hashlib
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import AwareDatetime
from sqlalchemy import and_, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from code_syncer.core import ssh
from code_syncer.core.outcome import RunStatus
from code_syncer.core.providers import api_capable
from code_syncer.server import audit
from code_syncer.server.deps import AdminAuth, Db
from code_syncer.server.errors import ApiError, not_found, unprocessable
from code_syncer.server.models import (
    AuditLog,
    Credential,
    GitServer,
    GitServerTeamAccess,
    Run,
    SyncJob,
    Team,
    User,
    Worker,
    Zone,
    ZoneFlowPolicy,
)
from code_syncer.server.paging import decode_cursor, encode_cursor
from code_syncer.server.schemas import (
    AdminRunOut,
    AuditLogOut,
    FlowPolicyIn,
    FlowPolicyOut,
    GitServerIn,
    GitServerOut,
    GitServerUpdate,
    MemberIn,
    MemberOut,
    Page,
    PasswordResetOut,
    TeamAccessIn,
    TeamAccessOut,
    TeamIn,
    TeamOut,
    TeamUpdate,
    UserCreatedOut,
    UserIn,
    UserOut,
    UserUpdate,
    WorkerCreatedOut,
    WorkerIn,
    WorkerOut,
    WorkerTokenOut,
    WorkerUpdate,
    ZoneIn,
    ZoneOut,
    ZoneUpdate,
)
from code_syncer.server.security import (
    generate_password,
    generate_token,
    hash_password,
    token_digest,
)
from code_syncer.server.services import audit_query, platform, worker_ops
from code_syncer.server.services import inspections as inspection_service
from code_syncer.server.services import jobs as job_service
from code_syncer.server.services import members as member_service
from code_syncer.server.services.audit_query import AuditFilter

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _commit_unique(db: Session, what: str) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", f"{what} already exists") from exc


def _live(db: Session, model: Any, object_id: str, what: str) -> Any:
    row = db.get(model, object_id)
    if row is None or row.deleted_at is not None:
        raise not_found(what)
    return row


def _reject_nulls(fields: dict[str, Any], nullable: frozenset[str] = frozenset()) -> None:
    for name, value in fields.items():
        if value is None and name not in nullable:
            raise unprocessable(f"{name} cannot be null")


def _patch(row: Any, fields: dict[str, Any], nullable: frozenset[str] = frozenset()) -> None:
    """Apply the fields a PATCH body set; ``null`` only where the column allows it."""
    _reject_nulls(fields, nullable)
    for name, value in fields.items():
        setattr(row, name, value)


def _user_audit(user: User) -> dict[str, Any]:
    return {
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "is_platform_admin": user.is_platform_admin,
        "status": user.status,
    }


@router.get("/users")
def list_users(auth: AdminAuth, db: Db) -> Page[UserOut]:
    rows = db.scalars(select(User).where(User.deleted_at.is_(None)).order_by(User.username))
    return Page(items=[UserOut.model_validate(u) for u in rows])


@router.post("/users", status_code=201)
def create_user(body: UserIn, auth: AdminAuth, db: Db) -> UserCreatedOut:
    password = generate_password()
    user = User(
        username=body.username,
        display_name=body.display_name,
        email=body.email,
        is_platform_admin=body.is_platform_admin,
        password_hash=hash_password(password),
        must_change_password=True,
    )
    db.add(user)
    _commit_unique(db, "user")
    audit.record(
        db,
        "user.create",
        "user",
        user.id,
        actor_user_id=auth.user.id,
        after={"username": user.username, "is_platform_admin": user.is_platform_admin},
    )
    db.commit()
    return UserCreatedOut(user=UserOut.model_validate(user), initial_password=password)


@router.patch("/users/{user_id}")
def update_user(user_id: str, body: UserUpdate, auth: AdminAuth, db: Db) -> UserOut:
    user: User = _live(db, User, user_id, "user")
    fields = body.model_dump(exclude_unset=True)
    before = _user_audit(user)
    platform.keep_an_admin(
        db,
        user,
        admin=fields.get("is_platform_admin", user.is_platform_admin) is not False,
        active=fields.get("status", user.status) != "disabled",
    )
    _patch(user, fields)
    if user.status != "active":
        platform.drop_sessions(db, user)
    if _user_audit(user) != before:
        audit.record(
            db,
            "user.update",
            "user",
            user.id,
            actor_user_id=auth.user.id,
            before=before,
            after=_user_audit(user),
        )
    db.commit()
    return UserOut.model_validate(user)


@router.post("/users/{user_id}/password")
def reset_user_password(user_id: str, auth: AdminAuth, db: Db) -> PasswordResetOut:
    """Issue a new one-time password; the user must change it and is signed out."""
    user: User = _live(db, User, user_id, "user")
    password = generate_password()
    user.password_hash = hash_password(password)
    user.must_change_password = True
    platform.drop_sessions(db, user)
    audit.record(db, "user.reset_password", "user", user.id, actor_user_id=auth.user.id)
    db.commit()
    return PasswordResetOut(password=password)


@router.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: str, auth: AdminAuth, db: Db) -> None:
    platform.delete_user(db, _live(db, User, user_id, "user"), actor_user_id=auth.user.id)
    db.commit()


@router.get("/teams")
def list_teams(auth: AdminAuth, db: Db) -> Page[TeamOut]:
    rows = db.scalars(select(Team).where(Team.deleted_at.is_(None)).order_by(Team.slug))
    return Page(items=[TeamOut.model_validate(t) for t in rows])


@router.post("/teams", status_code=201)
def create_team(body: TeamIn, auth: AdminAuth, db: Db) -> TeamOut:
    team = Team(slug=body.slug, name=body.name)
    db.add(team)
    _commit_unique(db, "team")
    audit.record(
        db,
        "team.create",
        "team",
        team.id,
        actor_user_id=auth.user.id,
        team_id=team.id,
        after={"slug": team.slug, "name": team.name},
    )
    db.commit()
    return TeamOut.model_validate(team)


def _team_by_slug(db: Session, slug: str) -> Team:
    team = db.scalars(select(Team).where(Team.slug == slug, Team.deleted_at.is_(None))).first()
    if team is None:
        raise not_found("team")
    return team


@router.patch("/teams/{slug}")
def update_team(slug: str, body: TeamUpdate, auth: AdminAuth, db: Db) -> TeamOut:
    team = _team_by_slug(db, slug)
    before = {"slug": team.slug, "name": team.name}
    _patch(team, body.model_dump(exclude_unset=True))
    after = {"slug": team.slug, "name": team.name}
    if after != before:
        audit.record(
            db,
            "team.update",
            "team",
            team.id,
            actor_user_id=auth.user.id,
            team_id=team.id,
            before=before,
            after=after,
        )
    db.commit()
    return TeamOut.model_validate(team)


@router.delete("/teams/{slug}", status_code=204)
def delete_team(slug: str, auth: AdminAuth, db: Db) -> None:
    platform.delete_team(db, _team_by_slug(db, slug), actor_user_id=auth.user.id)
    db.commit()


@router.get("/teams/{slug}/members")
def list_members(slug: str, auth: AdminAuth, db: Db) -> Page[MemberOut]:
    return Page(items=member_service.list_members(db, _team_by_slug(db, slug)))


@router.put("/teams/{slug}/members")
def set_member(slug: str, body: MemberIn, auth: AdminAuth, db: Db) -> MemberOut:
    out = member_service.set_member(
        db,
        _team_by_slug(db, slug),
        body.username,
        body.role,
        actor_user_id=auth.user.id,
        keep_owner=False,
    )
    db.commit()
    return out


@router.delete("/teams/{slug}/members/{user_id}", status_code=204)
def remove_member(slug: str, user_id: str, auth: AdminAuth, db: Db) -> None:
    member_service.remove_member(
        db, _team_by_slug(db, slug), user_id, actor_user_id=auth.user.id, keep_owner=False
    )
    db.commit()


@router.get("/runs")
def list_runs(
    auth: AdminAuth,
    db: Db,
    team_id: str | None = None,
    status: RunStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    cursor: str | None = None,
) -> Page[AdminRunOut]:
    """Status metadata of every team's runs, for operations (REQ-TEAM-02, design §5.1).

    No ref results, logs or job configuration: those need team membership.
    Names resolve even for deleted teams, jobs and workers (REQ-AUD-06).
    """
    stmt = (
        select(Run, Team.slug, Team.deleted_at, SyncJob.name, Worker.name)
        .join(Team, Team.id == Run.team_id)
        .join(SyncJob, SyncJob.id == Run.job_id)
        .outerjoin(Worker, Worker.id == Run.worker_id)
    )
    if team_id:
        stmt = stmt.where(Run.team_id == team_id)
    if status:
        stmt = stmt.where(Run.status == status)
    if cursor:
        stamp, row_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(Run.created_at < stamp, and_(Run.created_at == stamp, Run.id < row_id))
        )
    rows = db.execute(stmt.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1)).all()
    last = rows[limit - 1][0] if len(rows) > limit else None
    reasons = worker_ops.queue_reasons(db, [row[0] for row in rows[:limit]])
    return Page(
        items=[
            AdminRunOut(
                id=run.id,
                team_id=run.team_id,
                team=slug,
                team_deleted=deleted_at is not None,
                job_id=run.job_id,
                job_name=job_name,
                status=run.status,
                error_code=run.error_code,
                error_message=run.error_message,
                worker=worker_name,
                created_at=run.created_at,
                started_at=run.started_at,
                finished_at=run.finished_at,
                queue_reason=reasons.get(run.id),
            )
            for run, slug, deleted_at, job_name, worker_name in rows[:limit]
        ],
        next_cursor=encode_cursor(last.created_at, last.id) if last else None,
    )


@router.get("/zones")
def list_zones(auth: AdminAuth, db: Db) -> Page[ZoneOut]:
    rows = db.scalars(select(Zone).where(Zone.deleted_at.is_(None)).order_by(Zone.name))
    return Page(items=[ZoneOut.model_validate(z) for z in rows])


@router.post("/zones", status_code=201)
def create_zone(body: ZoneIn, auth: AdminAuth, db: Db) -> ZoneOut:
    zone = Zone(name=body.name, description=body.description)
    db.add(zone)
    _commit_unique(db, "zone")
    audit.record(
        db, "zone.create", "zone", zone.id, actor_user_id=auth.user.id, after={"name": zone.name}
    )
    db.commit()
    return ZoneOut.model_validate(zone)


@router.patch("/zones/{zone_id}")
def update_zone(zone_id: str, body: ZoneUpdate, auth: AdminAuth, db: Db) -> ZoneOut:
    zone: Zone = _live(db, Zone, zone_id, "zone")
    before = ZoneOut.model_validate(zone).model_dump()
    _patch(zone, body.model_dump(exclude_unset=True))
    after = ZoneOut.model_validate(zone).model_dump()
    if after != before:
        audit.record(
            db,
            "zone.update",
            "zone",
            zone.id,
            actor_user_id=auth.user.id,
            before=before,
            after=after,
        )
    _commit_unique(db, "zone")
    return ZoneOut.model_validate(zone)


@router.delete("/zones/{zone_id}", status_code=204)
def delete_zone(zone_id: str, auth: AdminAuth, db: Db) -> None:
    platform.delete_zone(db, _live(db, Zone, zone_id, "zone"), actor_user_id=auth.user.id)
    db.commit()


@router.get("/git-servers")
def list_git_servers(auth: AdminAuth, db: Db) -> Page[GitServerOut]:
    rows = db.scalars(
        select(GitServer).where(GitServer.deleted_at.is_(None)).order_by(GitServer.name)
    )
    return Page(items=[GitServerOut.model_validate(s) for s in rows])


def _git_server_audit(server: GitServer) -> dict[str, Any]:
    """What the audit keeps of a server. The CA bundle and known hosts decide whom
    workers trust, so a change to them must show: by digest, not in full."""
    return GitServerOut.model_validate(server).model_dump() | {
        "ca_bundle_sha256": _digest(server.ca_bundle),
        "ssh_known_hosts_sha256": _digest(server.ssh_known_hosts),
    }


def _digest(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest() if text else None


def _check_git_server(db: Db, body: GitServerIn) -> None:
    # Locked so that the zone cannot be deleted before this server commits.
    if not platform.lock_live(db, Zone, body.zone_id):
        raise not_found("zone")
    if not body.http_url and not body.ssh_url:
        raise unprocessable("an HTTP(S) or SSH URL is required")
    if body.ssh_url:
        # Host keys are registered, never learnt on first contact (ADR-0022).
        if not body.ssh_known_hosts:
            raise unprocessable("an SSH URL needs the server's host keys")
        try:
            ssh.parse_known_hosts(body.ssh_known_hosts, ssh.parse_address(body.ssh_url))
        except ssh.SshError as exc:
            raise ApiError(422, exc.code, str(exc)) from exc
    elif body.ssh_known_hosts:
        raise unprocessable("host keys need an SSH URL")
    if body.http_url and not body.http_url.startswith(("https://", "http://")):
        raise unprocessable("http_url must use https:// or http://")
    if body.http_url and body.http_url.startswith("http://") and body.ca_bundle:
        # Plain HTTP is an explicit per-server choice (ADR-0013); a CA has no meaning there.
        raise unprocessable("a CA bundle requires an https:// URL")
    if body.http_url and "@" in body.http_url.split("://", 1)[1].split("/", 1)[0]:
        raise unprocessable("http_url must not contain credentials")


def _normalize_ssh(fields: dict[str, Any]) -> None:
    """``ssh://`` only, without a trailing slash; no SSH URL, no host keys (§8.9)."""
    if "ssh_url" in fields and not (fields["ssh_url"] or "").strip():
        fields["ssh_url"] = None  # blank is no SSH URL
    if fields.get("ssh_url"):
        try:
            fields["ssh_url"] = ssh.parse_address(fields["ssh_url"]).url()
        except ssh.SshError as exc:
            raise ApiError(422, exc.code, str(exc)) from exc
    elif "ssh_url" in fields:
        fields["ssh_known_hosts"] = None
    if fields.get("ssh_known_hosts") is not None:
        fields["ssh_known_hosts"] = fields["ssh_known_hosts"].strip() or None


def _transports_in_use(db: Db, server: GitServer) -> None:
    """A transport credentials use cannot go away (design §4.3, ADR-0022)."""
    kinds = set(
        db.scalars(
            select(Credential.kind)
            .join(Team, Team.id == Credential.team_id)
            .where(
                Credential.git_server_id == server.id,
                Credential.deleted_at.is_(None),
                Team.deleted_at.is_(None),
            )
            .distinct()
        )
    )
    missing = sorted(k for k in kinds if not job_service.has_transport(server, k))
    if missing:
        raise unprocessable(
            "credentials on this server still use the address being removed", kinds=missing
        )


@router.post("/git-servers", status_code=201)
def create_git_server(body: GitServerIn, auth: AdminAuth, db: Db) -> GitServerOut:
    fields = body.model_dump()
    _normalize_ssh(fields)
    body = GitServerIn.model_validate(fields)
    _check_git_server(db, body)
    server = GitServer(**body.model_dump())
    db.add(server)
    _commit_unique(db, "git server")
    audit.record(
        db,
        "git_server.create",
        "git_server",
        server.id,
        actor_user_id=auth.user.id,
        after=_git_server_audit(server),
    )
    db.commit()
    return GitServerOut.model_validate(server)


@router.patch("/git-servers/{server_id}")
def update_git_server(
    server_id: str, body: GitServerUpdate, auth: AdminAuth, db: Db
) -> GitServerOut:
    server: GitServer = _live(db, GitServer, server_id, "git server")
    before = _git_server_audit(server)
    fields = body.model_dump(exclude_unset=True)
    nullable = frozenset({"http_url", "ssh_url", "ca_bundle", "ssh_known_hosts"})
    _reject_nulls(fields, nullable)
    _normalize_ssh(fields)
    current = {name: getattr(server, name) for name in GitServerIn.model_fields}
    _check_git_server(db, GitServerIn.model_validate(current | fields))  # as it will be
    _patch(server, fields, nullable)
    _transports_in_use(db, server)
    # The server row is written (locked) before its credentials, the order
    # update_credential takes too; keep it so (design §11.1).
    db.flush()
    switched_off: list[str] = []
    if not api_capable(server.provider):
        # Without a platform API no credential here can use one (ADR-0020, §11.1).
        switched_off = list(
            db.scalars(
                update(Credential)
                .where(Credential.git_server_id == server.id, Credential.api_enabled.is_(True))
                # The reminder stays only with an expiry to remind of (design §11.2).
                .values(
                    api_enabled=False,
                    expiry_reminder_enabled=Credential.expires_at.is_not(None),
                )
                .returning(Credential.id)
            )
        )
    after = _git_server_audit(server)
    if switched_off:
        after["credentials_api_disabled"] = switched_off
    if after != before:
        audit.record(
            db,
            "git_server.update",
            "git_server",
            server.id,
            actor_user_id=auth.user.id,
            before=before,
            after=after,
        )
    _commit_unique(db, "git server")
    return GitServerOut.model_validate(server)


@router.delete("/git-servers/{server_id}", status_code=204)
def delete_git_server(server_id: str, auth: AdminAuth, db: Db) -> None:
    server = _live(db, GitServer, server_id, "git server")
    platform.delete_git_server(db, server, actor_user_id=auth.user.id)
    db.commit()


# ---- access levels and flow policies (design §5.3) ---------------------------------


@router.get("/git-servers/{server_id}/team-access")
def list_team_access(server_id: str, auth: AdminAuth, db: Db) -> Page[TeamAccessOut]:
    server: GitServer = _live(db, GitServer, server_id, "git server")
    rows = db.execute(
        select(GitServerTeamAccess, Team.slug)
        .join(Team, Team.id == GitServerTeamAccess.team_id)
        .where(GitServerTeamAccess.git_server_id == server.id, Team.deleted_at.is_(None))
        .order_by(Team.slug)
    ).all()
    return Page(
        items=[
            TeamAccessOut(team_id=a.team_id, team=slug, access=a.access)  # type: ignore[arg-type]
            for a, slug in rows
        ]
    )


@router.put("/git-servers/{server_id}/team-access")
def set_team_access(server_id: str, body: TeamAccessIn, auth: AdminAuth, db: Db) -> TeamAccessOut:
    """Override the server's default access for one team (REQ-SRV-04)."""
    server: GitServer = _live(db, GitServer, server_id, "git server")
    team = _team_by_slug(db, body.team)
    row = db.scalars(
        select(GitServerTeamAccess).where(
            GitServerTeamAccess.git_server_id == server.id, GitServerTeamAccess.team_id == team.id
        )
    ).first()
    before = None if row is None else {"team": team.slug, "access": row.access}
    if row is None:
        row = GitServerTeamAccess(git_server_id=server.id, team_id=team.id, access=body.access)
        db.add(row)
    row.access = body.access
    audit.record(
        db,
        "git_server.team_access.set",
        "git_server",
        server.id,
        actor_user_id=auth.user.id,
        team_id=team.id,
        before=before,
        after={"team": team.slug, "access": body.access},
    )
    _commit_unique(db, "access override")
    return TeamAccessOut(team_id=team.id, team=team.slug, access=body.access)


@router.delete("/git-servers/{server_id}/team-access/{team_id}", status_code=204)
def remove_team_access(server_id: str, team_id: str, auth: AdminAuth, db: Db) -> None:
    """Back to the server's default access for that team."""
    server: GitServer = _live(db, GitServer, server_id, "git server")
    row = db.scalars(
        select(GitServerTeamAccess).where(
            GitServerTeamAccess.git_server_id == server.id, GitServerTeamAccess.team_id == team_id
        )
    ).first()
    if row is None:
        raise not_found("access override")
    db.delete(row)
    audit.record(
        db,
        "git_server.team_access.remove",
        "git_server",
        server.id,
        actor_user_id=auth.user.id,
        team_id=team_id,
        before={"access": row.access},
    )
    db.commit()


@router.get("/zone-flow-policies")
def list_flow_policies(auth: AdminAuth, db: Db) -> Page[FlowPolicyOut]:
    rows = db.scalars(
        select(ZoneFlowPolicy).order_by(
            ZoneFlowPolicy.source_zone_id, ZoneFlowPolicy.target_zone_id
        )
    )
    return Page(items=[FlowPolicyOut.model_validate(r) for r in rows])


@router.put("/zone-flow-policies")
def set_flow_policy(body: FlowPolicyIn, auth: AdminAuth, db: Db) -> FlowPolicyOut:
    """Allow or deny one source zone -> target zone direction (REQ-ZONE-01)."""
    for zone_id in sorted({body.source_zone_id, body.target_zone_id}):
        # Locked so that the zone cannot be deleted before this policy commits.
        if not platform.lock_live(db, Zone, zone_id):
            raise not_found("zone")
    row = db.scalars(
        select(ZoneFlowPolicy).where(
            ZoneFlowPolicy.source_zone_id == body.source_zone_id,
            ZoneFlowPolicy.target_zone_id == body.target_zone_id,
        )
    ).first()
    before = None if row is None else {"policy": row.policy}
    if row is None:
        row = ZoneFlowPolicy(
            source_zone_id=body.source_zone_id,
            target_zone_id=body.target_zone_id,
            policy=body.policy,
        )
        db.add(row)
    row.policy = body.policy
    db.flush()
    audit.record(
        db,
        "zone_flow_policy.set",
        "zone_flow_policy",
        row.id,
        actor_user_id=auth.user.id,
        before=before,
        after=body.model_dump(),
    )
    _commit_unique(db, "flow policy")
    return FlowPolicyOut.model_validate(row)


@router.delete("/zone-flow-policies/{policy_id}", status_code=204)
def remove_flow_policy(policy_id: str, auth: AdminAuth, db: Db) -> None:
    """Back to the default: allowed within a zone, denied across zones."""
    row = db.get(ZoneFlowPolicy, policy_id)
    if row is None:
        raise not_found("flow policy")
    db.delete(row)
    audit.record(
        db,
        "zone_flow_policy.remove",
        "zone_flow_policy",
        row.id,
        actor_user_id=auth.user.id,
        before={
            "source_zone_id": row.source_zone_id,
            "target_zone_id": row.target_zone_id,
            "policy": row.policy,
        },
    )
    db.commit()


@router.get("/workers")
def list_workers(auth: AdminAuth, db: Db) -> Page[WorkerOut]:
    rows = db.scalars(select(Worker).where(Worker.deleted_at.is_(None)).order_by(Worker.name))
    return Page(items=[_worker_out(w) for w in rows])


def _worker_out(worker: Worker) -> WorkerOut:
    """With the online state as the Server sees it (design §11.1): the browser's clock
    need not agree with the Server's."""
    out = WorkerOut.model_validate(worker)
    out.online = inspection_service.is_online(worker)
    return out


def _lock_zones(db: Db, zone_ids: list[str]) -> None:
    # Locked so that the zones cannot be deleted before this worker commits.
    for zone_id in sorted(set(zone_ids)):
        if not platform.lock_live(db, Zone, zone_id):
            raise not_found("zone")


def _worker_audit(worker: Worker) -> dict[str, Any]:
    return {
        "name": worker.name,
        "zones": worker.zones,
        "max_concurrency": worker.max_concurrency,
        "status": worker.status,
    }


@router.post("/workers", status_code=201)
def create_worker(body: WorkerIn, auth: AdminAuth, db: Db) -> WorkerCreatedOut:
    _lock_zones(db, body.zone_ids)
    token = generate_token()
    worker = Worker(
        name=body.name,
        zones=sorted(set(body.zone_ids)),
        max_concurrency=body.max_concurrency,
        token_hash=token_digest(token),
    )
    db.add(worker)
    _commit_unique(db, "worker")
    audit.record(
        db,
        "worker.create",
        "worker",
        worker.id,
        actor_user_id=auth.user.id,
        after={"name": worker.name, "zones": worker.zones},
    )
    db.commit()
    return WorkerCreatedOut(worker=_worker_out(worker), token=token)


@router.patch("/workers/{worker_id}")
def update_worker(worker_id: str, body: WorkerUpdate, auth: AdminAuth, db: Db) -> WorkerOut:
    worker: Worker = _live(db, Worker, worker_id, "worker")
    fields = body.model_dump(exclude_unset=True)
    if worker.builtin and (
        fields.get("name", worker.name) != worker.name or fields.get("zone_ids") not in (None, [])
    ):
        raise unprocessable("the built-in worker keeps its name and covers every zone")
    before = _worker_audit(worker)
    if "zone_ids" in fields:
        zone_ids = fields.pop("zone_ids")
        if zone_ids is None:
            raise unprocessable("zone_ids cannot be null")
        _lock_zones(db, zone_ids)
        worker.zones = sorted(set(zone_ids))
    _patch(worker, fields)
    after = _worker_audit(worker)
    if after != before:
        audit.record(
            db,
            "worker.update",
            "worker",
            worker.id,
            actor_user_id=auth.user.id,
            before=before,
            after=after,
        )
    _commit_unique(db, "worker")
    return _worker_out(worker)


@router.post("/workers/{worker_id}/token")
def rotate_worker_token(worker_id: str, auth: AdminAuth, db: Db) -> WorkerTokenOut:
    """Issue a new token; the old one stops working at once (design §10.1)."""
    worker: Worker = _live(db, Worker, worker_id, "worker")
    if worker.builtin:
        raise unprocessable("the built-in worker's token is issued by all-in-one")
    token = generate_token()
    worker.token_hash = token_digest(token)
    audit.record(db, "worker.rotate_token", "worker", worker.id, actor_user_id=auth.user.id)
    db.commit()
    return WorkerTokenOut(token=token)


@router.delete("/workers/{worker_id}", status_code=204)
def delete_worker(worker_id: str, auth: AdminAuth, db: Db) -> None:
    platform.delete_worker(db, _live(db, Worker, worker_id, "worker"), actor_user_id=auth.user.id)
    db.commit()


@router.get("/audit-logs")
def list_audit_logs(
    auth: AdminAuth,
    db: Db,
    team_id: str | None = None,
    platform_only: bool = False,
    action: str | None = None,
    object_type: str | None = None,
    object_id: str | None = None,
    actor_user_id: str | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: str | None = None,
) -> Page[AuditLogOut]:
    """Every audit record (REQ-AUD-04); ``platform_only`` keeps those of no team."""
    if team_id and platform_only:
        raise unprocessable("team_id and platform_only exclude each other")
    scope = (
        AuditLog.team_id.is_(None)
        if platform_only
        else AuditLog.team_id == team_id
        if team_id
        else true()
    )
    filters = AuditFilter(action, object_type, object_id, actor_user_id, since, until)
    return audit_query.query(db, scope, filters, limit, cursor)
