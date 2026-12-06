"""Platform administration (admin only)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from code_syncer.core.outcome import RunStatus
from code_syncer.server import audit
from code_syncer.server.deps import AdminAuth, Db
from code_syncer.server.errors import ApiError, not_found, unprocessable
from code_syncer.server.models import GitServer, Run, SyncJob, Team, User, Worker, Zone
from code_syncer.server.paging import decode_cursor, encode_cursor
from code_syncer.server.schemas import (
    AdminRunOut,
    GitServerIn,
    GitServerOut,
    MemberIn,
    MemberOut,
    Page,
    TeamIn,
    TeamOut,
    UserCreatedOut,
    UserIn,
    UserOut,
    WorkerCreatedOut,
    WorkerIn,
    WorkerOut,
    ZoneIn,
    ZoneOut,
)
from code_syncer.server.security import (
    generate_password,
    generate_token,
    hash_password,
    token_digest,
)
from code_syncer.server.services import members as member_service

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


@router.get("/git-servers")
def list_git_servers(auth: AdminAuth, db: Db) -> Page[GitServerOut]:
    rows = db.scalars(
        select(GitServer).where(GitServer.deleted_at.is_(None)).order_by(GitServer.name)
    )
    return Page(items=[GitServerOut.model_validate(s) for s in rows])


@router.post("/git-servers", status_code=201)
def create_git_server(body: GitServerIn, auth: AdminAuth, db: Db) -> GitServerOut:
    _live(db, Zone, body.zone_id, "zone")
    if not body.http_url and not body.ssh_url:
        raise unprocessable("an HTTP(S) or SSH URL is required")
    if body.http_url and not body.http_url.startswith(("https://", "http://")):
        raise unprocessable("http_url must use https:// or http://")
    if body.http_url and body.http_url.startswith("http://") and body.ca_bundle:
        # Plain HTTP is an explicit per-server choice (ADR-0013); a CA has no meaning there.
        raise unprocessable("a CA bundle requires an https:// URL")
    if body.http_url and "@" in body.http_url.split("://", 1)[1].split("/", 1)[0]:
        raise unprocessable("http_url must not contain credentials")
    server = GitServer(**body.model_dump())
    db.add(server)
    _commit_unique(db, "git server")
    audit.record(
        db,
        "git_server.create",
        "git_server",
        server.id,
        actor_user_id=auth.user.id,
        after=GitServerOut.model_validate(server).model_dump(),
    )
    db.commit()
    return GitServerOut.model_validate(server)


@router.get("/workers")
def list_workers(auth: AdminAuth, db: Db) -> Page[WorkerOut]:
    rows = db.scalars(select(Worker).where(Worker.deleted_at.is_(None)).order_by(Worker.name))
    return Page(items=[WorkerOut.model_validate(w) for w in rows])


@router.post("/workers", status_code=201)
def create_worker(body: WorkerIn, auth: AdminAuth, db: Db) -> WorkerCreatedOut:
    for zone_id in body.zone_ids:
        _live(db, Zone, zone_id, "zone")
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
    return WorkerCreatedOut(worker=WorkerOut.model_validate(worker), token=token)
