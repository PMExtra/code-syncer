"""Reading the operation audit (REQ-AUD-04, design §14.5)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from code_syncer.server.models import AuditLog, User
from code_syncer.server.paging import decode_cursor, encode_cursor
from code_syncer.server.schemas import AuditLogOut, Page


@dataclass(frozen=True)
class AuditFilter:
    action: str | None = None
    object_type: str | None = None
    object_id: str | None = None
    actor_user_id: str | None = None
    since: datetime | None = None  # inclusive
    until: datetime | None = None  # exclusive


def query(
    db: Session, scope: Any, filters: AuditFilter, limit: int, cursor: str | None
) -> Page[AuditLogOut]:
    """``scope`` is a SQL condition on AuditLog chosen by the caller (team or platform).

    Newest first, keyset-paged on (created_at, id). The actor's name is resolved even
    when the user has been deleted (REQ-AUD-06).
    """
    stmt = (
        select(AuditLog, User.username)
        .outerjoin(User, User.id == AuditLog.actor_user_id)
        .where(scope)
    )
    if filters.action:
        stmt = stmt.where(AuditLog.action == filters.action)
    if filters.object_type:
        stmt = stmt.where(AuditLog.object_type == filters.object_type)
    if filters.object_id:
        stmt = stmt.where(AuditLog.object_id == filters.object_id)
    if filters.actor_user_id:
        stmt = stmt.where(AuditLog.actor_user_id == filters.actor_user_id)
    if filters.since:
        stmt = stmt.where(AuditLog.created_at >= filters.since)
    if filters.until:
        stmt = stmt.where(AuditLog.created_at < filters.until)
    if cursor:
        stamp, row_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                AuditLog.created_at < stamp,
                and_(AuditLog.created_at == stamp, AuditLog.id < row_id),
            )
        )
    rows = db.execute(
        stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit + 1)
    ).all()
    last = rows[limit - 1][0] if len(rows) > limit else None
    return Page(
        items=[
            AuditLogOut(
                id=log.id,
                team_id=log.team_id,
                actor_user_id=log.actor_user_id,
                actor=username,
                action=log.action,
                object_type=log.object_type,
                object_id=log.object_id,
                before=log.before,
                after=log.after,
                created_at=log.created_at,
            )
            for log, username in rows[:limit]
        ],
        next_cursor=encode_cursor(last.created_at, last.id) if last else None,
    )
