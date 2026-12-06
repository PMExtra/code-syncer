"""Platform-level lifecycle: deleting users, teams, zones, Git servers and workers.

Deletion is soft (design §14.2) and follows the rules in design §4.3. Every check that
counts references first takes a row lock (a write that changes nothing, as SQLite
ignores SELECT ... FOR UPDATE), so a concurrent change cannot slip in between the
check and the deletion.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import RunStatus
from code_syncer.server import audit
from code_syncer.server.errors import not_found, unprocessable
from code_syncer.server.models import (
    Credential,
    GitServer,
    JobRemote,
    Run,
    SyncJob,
    Team,
    TeamMember,
    User,
    UserSession,
    Worker,
    Zone,
    ZoneFlowPolicy,
    utcnow,
)


def lock_live(db: Session, model: Any, object_id: str) -> bool:
    """Lock a row that is not deleted; False when it is gone or deleted (also when a
    concurrent request deleted it while this one waited for the lock)."""
    result = db.execute(
        update(model)
        .where(model.id == object_id, model.deleted_at.is_(None))
        .values(id=model.id)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount == 1)  # type: ignore[attr-defined]


def _lock_for_delete(db: Session, model: Any, row: Any, what: str) -> None:
    """Two concurrent deletions: the second finds the row gone (404)."""
    if not lock_live(db, model, row.id):
        raise not_found(what)


# ---- users -------------------------------------------------------------------


_ACTIVE_ADMIN = (
    User.is_platform_admin.is_(True),
    User.status == "active",
    User.deleted_at.is_(None),
)


def _other_active_admins(db: Session, user: User) -> int:
    return (
        db.scalar(select(func.count()).select_from(User).where(*_ACTIVE_ADMIN, User.id != user.id))
        or 0
    )


def keep_an_admin(db: Session, user: User, *, admin: bool, active: bool) -> None:
    """Refuse a change that would leave no active platform admin (design §4.3).

    Locks every active admin first: two admins disabling each other at the same moment
    are serialized, and the second sees the first one's change.
    """
    if not (user.is_platform_admin and user.status == "active" and user.deleted_at is None):
        return
    if admin and active:
        return
    db.execute(
        update(User)
        .where(*_ACTIVE_ADMIN)
        .values(status=User.status)
        .execution_options(synchronize_session=False)
    )
    if not _other_active_admins(db, user):
        raise unprocessable("the last active platform administrator must stay")


def drop_sessions(db: Session, user: User) -> None:
    db.execute(delete(UserSession).where(UserSession.user_id == user.id))


def delete_user(db: Session, user: User, *, actor_user_id: str) -> None:
    if user.id == actor_user_id:
        raise unprocessable("you cannot delete yourself")
    _lock_for_delete(db, User, user, "user")
    keep_an_admin(db, user, admin=False, active=False)
    user.deleted_at = utcnow()
    drop_sessions(db, user)
    teams = list(db.scalars(select(TeamMember.team_id).where(TeamMember.user_id == user.id)))
    db.execute(delete(TeamMember).where(TeamMember.user_id == user.id))
    audit.record(
        db,
        "user.delete",
        "user",
        user.id,
        actor_user_id=actor_user_id,
        before={"username": user.username, "teams": sorted(teams)},
    )


# ---- teams -------------------------------------------------------------------


def delete_team(db: Session, team: Team, *, actor_user_id: str) -> None:
    """Disable the team's jobs and cancel their queued runs; running runs finish."""
    # Job saves lock the team row too: none can create or re-enable a job after this.
    _lock_for_delete(db, Team, team, "team")
    now = utcnow()
    team.deleted_at = now
    db.execute(
        update(SyncJob)
        .where(SyncJob.team_id == team.id, SyncJob.deleted_at.is_(None))
        .values(enabled=False)
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(Run)
        .where(Run.team_id == team.id, Run.status == RunStatus.QUEUED)
        .values(
            status=RunStatus.CANCELED,
            finished_at=now,
            error_code=ErrorCode.CANCELED,
            error_message="team deleted",
        )
        .execution_options(synchronize_session=False)
    )
    audit.record(
        db,
        "team.delete",
        "team",
        team.id,
        actor_user_id=actor_user_id,
        team_id=team.id,
        before={"slug": team.slug, "name": team.name},
    )


# ---- zones and Git servers ---------------------------------------------------------


def delete_zone(db: Session, zone: Zone, *, actor_user_id: str) -> None:
    _lock_for_delete(db, Zone, zone, "zone")
    server = db.scalar(
        select(GitServer.id).where(GitServer.zone_id == zone.id, GitServer.deleted_at.is_(None))
    )
    if server is not None:
        raise unprocessable("zone still has Git servers")
    workers = db.scalars(select(Worker).where(Worker.deleted_at.is_(None)))
    if any(zone.id in (w.zones or []) for w in workers):
        raise unprocessable("zone still has workers")
    zone.deleted_at = utcnow()
    # Its flow policies would never apply again; a new zone of the same name gets a new id.
    touches = or_(
        ZoneFlowPolicy.source_zone_id == zone.id, ZoneFlowPolicy.target_zone_id == zone.id
    )
    policies = [
        {"source_zone_id": r.source_zone_id, "target_zone_id": r.target_zone_id, "policy": r.policy}
        for r in db.scalars(select(ZoneFlowPolicy).where(touches).order_by(ZoneFlowPolicy.id))
    ]
    db.execute(delete(ZoneFlowPolicy).where(touches))
    audit.record(
        db,
        "zone.delete",
        "zone",
        zone.id,
        actor_user_id=actor_user_id,
        before={"name": zone.name, "flow_policies": policies},
    )


def delete_git_server(db: Session, server: GitServer, *, actor_user_id: str) -> None:
    _lock_for_delete(db, GitServer, server, "git server")
    credential = db.scalar(
        select(Credential.id)
        .join(Team, Team.id == Credential.team_id)
        .where(
            Credential.git_server_id == server.id,
            Credential.deleted_at.is_(None),
            Team.deleted_at.is_(None),
        )
    )
    if credential is not None:
        raise unprocessable("Git server still has credentials")
    remote = db.scalar(
        select(JobRemote.id)
        .join(SyncJob, SyncJob.id == JobRemote.job_id)
        .join(Team, Team.id == SyncJob.team_id)
        .where(
            JobRemote.git_server_id == server.id,
            JobRemote.deleted_at.is_(None),
            SyncJob.deleted_at.is_(None),
            Team.deleted_at.is_(None),
        )
    )
    if remote is not None:
        raise unprocessable("Git server is used by jobs")
    server.deleted_at = utcnow()
    audit.record(
        db,
        "git_server.delete",
        "git_server",
        server.id,
        actor_user_id=actor_user_id,
        before={"name": server.name},
    )


# ---- workers -------------------------------------------------------------------


def delete_worker(db: Session, worker: Worker, *, actor_user_id: str) -> None:
    """Revoke the token; the worker's running runs are reaped when their leases expire."""
    if worker.builtin:
        raise unprocessable("the built-in worker cannot be deleted")
    _lock_for_delete(db, Worker, worker, "worker")
    worker.deleted_at = utcnow()
    worker.token_hash = None
    audit.record(
        db,
        "worker.delete",
        "worker",
        worker.id,
        actor_user_id=actor_user_id,
        before={"name": worker.name},
    )
