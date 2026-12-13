"""Credential events: invalid credentials and expiry reminders (design §11.2, §13).

Both are faults of a credential, de-duplicated by ``NotifyState`` like a job's
failures; neither has a recovery notice. Credential events belong to no job, so only
team-wide subscriptions receive them (design §13.3).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from code_syncer.server.models import Credential, GitServer, NotifyState, Team, utcnow
from code_syncer.server.services.notify_events import enqueue

if TYPE_CHECKING:
    from code_syncer.server.config import Settings

CREDENTIAL = "credential"
INVALID = "credential_invalid"
EXPIRING = "credential_expiring"
CHECK_BATCH = 500


def invalid(db: Session, cred: Credential, settings: Settings) -> None:
    """The credential was just marked invalid: told once per secret (design §13.2)."""
    team = db.get(Team, cred.team_id)
    if cred.deleted_at is not None or team is None or team.deleted_at is not None:
        return  # e.g. a run still out when the credential was deleted
    now = utcnow()
    held_back = _fault(db, cred.id, INVALID, f"secret:{cred.secret_version}", now, settings)
    if held_back is None:
        return
    lines = [f"认证失败：{cred.last_error or '凭据无效'}", "请更新凭据，或在凭据页面测试连接。"]
    if held_back:
        lines.append(f"上次通知后又发生 {held_back} 次。")
    _tell(db, cred, INVALID, lines, now, settings)


def cleared(db: Session, credential_id: str, event: str | None = None) -> None:
    """Forget a credential's fault state: valid again, a new secret, or deleted."""
    where = [NotifyState.subject_type == CREDENTIAL, NotifyState.subject_id == credential_id]
    if event is not None:
        where.append(NotifyState.event == event)
    db.execute(delete(NotifyState).where(*where))


def check_expiring(db: Session, settings: Settings, now: datetime | None = None) -> int:
    """Remind of credentials close to or past their expiry (design §11.2).

    Returns how many reminders were queued. Reminders repeat once per quiet period
    until the expiry changes or the reminder goes off; states of credentials no
    longer due are dropped without a notice.
    """
    now = now or utcnow()
    told = 0
    due: set[str] = set()
    after = ""
    while True:
        batch = list(
            db.scalars(
                select(Credential)
                .join(Team, Team.id == Credential.team_id)
                .where(
                    Credential.id > after,
                    Credential.deleted_at.is_(None),
                    Credential.expiry_reminder_enabled.is_(True),
                    Credential.expires_at.is_not(None),
                    Team.deleted_at.is_(None),
                )
                .order_by(Credential.id)
                .limit(CHECK_BATCH)
            )
        )
        for cred in batch:
            assert cred.expires_at is not None  # noqa: S101 - selected so
            left = cred.expires_at - now
            if left >= timedelta(days=cred.reminder_days):
                continue
            due.add(cred.id)
            fingerprint = f"expires:{cred.expires_at.date().isoformat()}"
            if _fault(db, cred.id, EXPIRING, fingerprint, now, settings) is not None:
                _tell(db, cred, EXPIRING, _expiry_lines(cred.expires_at, left), now, settings)
                told += 1
        if len(batch) < CHECK_BATCH:
            break
        after = batch[-1].id
    # States of deleted credentials or teams, e.g. one a late report wrote meanwhile.
    gone = (
        select(Credential.id)
        .join(Team, Team.id == Credential.team_id)
        .where((Credential.deleted_at.is_not(None)) | (Team.deleted_at.is_not(None)))
    )
    db.execute(
        delete(NotifyState).where(
            NotifyState.subject_type == CREDENTIAL, NotifyState.subject_id.in_(gone)
        )
    )
    stale = [
        sid
        for sid in db.scalars(
            select(NotifyState.subject_id).where(
                NotifyState.subject_type == CREDENTIAL, NotifyState.event == EXPIRING
            )
        )
        if sid not in due
    ]
    if stale:
        db.execute(
            delete(NotifyState).where(
                NotifyState.subject_type == CREDENTIAL,
                NotifyState.event == EXPIRING,
                NotifyState.subject_id.in_(stale),
            )
        )
    db.commit()
    return told


def _expiry_lines(expires_at: datetime, left: timedelta) -> list[str]:
    day = expires_at.date().isoformat()
    if left <= timedelta():
        return [f"凭据已于 {day}（UTC）过期，使用它的同步会失败。", "请尽快更换凭据。"]
    days = left.days
    when = "不到 1 天" if days == 0 else f"{days} 天"
    return [f"凭据将于 {day}（UTC）到期，还剩 {when}。", "请在到期前更换凭据。"]


def _fault(
    db: Session, subject_id: str, event: str, fingerprint: str, now: datetime, settings: Settings
) -> int | None:
    """How many were held back since the last notice, if this one is to go; else None."""
    state = db.scalar(
        select(NotifyState).where(
            NotifyState.subject_type == CREDENTIAL,
            NotifyState.subject_id == subject_id,
            NotifyState.event == event,
        )
    )
    if state is None:
        db.add(
            NotifyState(
                subject_type=CREDENTIAL,
                subject_id=subject_id,
                event=event,
                fingerprint=fingerprint,
                last_sent_at=now,
                suppressed_count=0,
            )
        )
        return 0
    quiet = timedelta(hours=settings.notifications.quiet_hours)
    if state.fingerprint == fingerprint and now - state.last_sent_at < quiet:
        state.suppressed_count += 1
        return None
    held_back = state.suppressed_count if state.fingerprint == fingerprint else 0
    state.fingerprint, state.last_sent_at, state.suppressed_count = fingerprint, now, 0
    return held_back


def _tell(
    db: Session,
    cred: Credential,
    event: str,
    lines: list[str],
    now: datetime,
    settings: Settings,
) -> None:
    team = db.get(Team, cred.team_id)
    slug = team.slug if team is not None else cred.team_id
    server = db.get(GitServer, cred.git_server_id)
    link = None
    if settings.server_url is not None:
        link = f"{settings.server_url.origin}/t/{slug}/credentials"
    payload: dict[str, Any] = {
        "team": slug,
        "credential_id": cred.id,
        "credential": cred.name,
        "git_server": server.name if server is not None else cred.git_server_id,
        "expires_at": cred.expires_at.isoformat() if cred.expires_at else None,
        "occurred_at": now.isoformat(),
        "lines": [f"服务器：{server.name if server is not None else cred.git_server_id}", *lines],
        "link": link,
    }
    enqueue(db, cred.team_id, None, event, payload)
