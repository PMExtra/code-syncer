"""Team membership, shared by owners (team API) and platform admins (design §5.1)."""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from code_syncer.server import audit
from code_syncer.server.errors import ApiError, not_found, unprocessable
from code_syncer.server.models import Team, TeamMember, User
from code_syncer.server.schemas import MemberOut, RoleName

OWNER = "owner"


def list_members(db: Session, team: Team) -> list[MemberOut]:
    rows = db.execute(
        select(TeamMember, User)
        .join(User, User.id == TeamMember.user_id)
        .where(TeamMember.team_id == team.id, User.deleted_at.is_(None))
        .order_by(User.username)
    ).all()
    return [
        MemberOut(user_id=u.id, username=u.username, role=m.role)  # type: ignore[arg-type]
        for m, u in rows
    ]


def _lock_team(db: Session, team: Team) -> None:
    """Serialize membership changes of one team, so that two owners demoting each other
    at the same moment cannot both pass the last-owner check (a write that changes
    nothing; SQLite ignores SELECT ... FOR UPDATE)."""
    db.execute(
        update(Team)
        .where(Team.id == team.id)
        .values(status=Team.status)
        .execution_options(synchronize_session=False)
    )


def _require_owner(db: Session, team: Team, actor_user_id: str) -> None:
    """Re-check the actor under the team lock: an owner demoted by a concurrent request
    must not complete a change authorized before the demotion."""
    role = db.scalar(
        select(TeamMember.role).where(
            TeamMember.team_id == team.id, TeamMember.user_id == actor_user_id
        )
    )
    if role != OWNER:
        raise ApiError(403, "FORBIDDEN", "requires team role owner or higher")


def _owners_after(db: Session, team: Team, user_id: str, role: str | None) -> int:
    """How many live owners the team has once ``user_id`` gets ``role`` (None = removed)."""
    others = (
        db.scalar(
            select(func.count())
            .select_from(TeamMember)
            .join(User, User.id == TeamMember.user_id)
            .where(
                TeamMember.team_id == team.id,
                TeamMember.role == OWNER,
                TeamMember.user_id != user_id,
                User.deleted_at.is_(None),
            )
        )
        or 0
    )
    return others + (1 if role == OWNER else 0)


def _check_last_owner(
    db: Session, team: Team, member: TeamMember, role: str | None, keep_owner: bool
) -> None:
    if (
        keep_owner
        and member.role == OWNER
        and role != OWNER
        and _owners_after(db, team, member.user_id, role) == 0
    ):
        raise unprocessable("a team must keep at least one owner")


def set_member(
    db: Session,
    team: Team,
    username: str,
    role: RoleName,
    *,
    actor_user_id: str,
    keep_owner: bool,
) -> MemberOut:
    """Add an existing user or change their role.

    ``keep_owner`` is set for changes made by a team owner: the actor must still be an
    owner and the team must keep one. Platform admins act without it, to repair a team.
    """
    user = db.scalars(
        select(User).where(User.username == username, User.deleted_at.is_(None))
    ).first()
    if user is None:
        raise unprocessable("unknown user")
    _lock_team(db, team)
    if keep_owner:
        _require_owner(db, team, actor_user_id)
    member = db.scalars(
        select(TeamMember).where(TeamMember.team_id == team.id, TeamMember.user_id == user.id)
    ).first()
    before = None if member is None else {"username": user.username, "role": member.role}
    if member is None:
        member = TeamMember(team_id=team.id, user_id=user.id, role=role)
        db.add(member)
    else:
        _check_last_owner(db, team, member, role, keep_owner)
        member.role = role
    if before != {"username": user.username, "role": role}:
        audit.record(
            db,
            "team.member.set",
            "team_member",
            user.id,
            actor_user_id=actor_user_id,
            team_id=team.id,
            before=before,
            after={"username": user.username, "role": role},
        )
    return MemberOut(user_id=user.id, username=user.username, role=role)


def remove_member(
    db: Session, team: Team, user_id: str, *, actor_user_id: str, keep_owner: bool
) -> None:
    _lock_team(db, team)
    if keep_owner:
        _require_owner(db, team, actor_user_id)
    row = db.execute(
        select(TeamMember, User)
        .join(User, User.id == TeamMember.user_id)
        .where(TeamMember.team_id == team.id, TeamMember.user_id == user_id)
    ).first()
    if row is None:
        raise not_found("member")
    member, user = row
    _check_last_owner(db, team, member, None, keep_owner)
    db.delete(member)
    audit.record(
        db,
        "team.member.remove",
        "team_member",
        user_id,
        actor_user_id=actor_user_id,
        team_id=team.id,
        before={"username": user.username, "role": member.role},
    )
