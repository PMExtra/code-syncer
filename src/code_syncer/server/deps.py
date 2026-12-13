"""Request dependencies: DB session, user auth + CSRF, team context, worker auth."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Path, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from code_syncer.core.protocol import PROTOCOL_HEADER, SUPPORTED_PROTOCOL_VERSIONS
from code_syncer.server.config import Settings
from code_syncer.server.errors import ApiError, not_found
from code_syncer.server.models import Team, TeamMember, User, UserSession, Worker, utcnow
from code_syncer.server.run_logs import RunLogStore
from code_syncer.server.security import Vault, constant_time_equals, token_digest
from code_syncer.server.services import worker_ops
from code_syncer.server.team_scope import Role, TeamContext

log = logging.getLogger(__name__)

SESSION_COOKIE = "cs_session"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def get_db(request: Request) -> Iterator[Session]:
    with request.app.state.sessionmaker() as session:
        yield session


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_vault(request: Request) -> Vault:
    vault: Vault = request.app.state.vault
    return vault


def get_logs(request: Request) -> RunLogStore:
    logs: RunLogStore = request.app.state.run_logs
    return logs


Db = Annotated[Session, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
VaultDep = Annotated[Vault, Depends(get_vault)]
LogsDep = Annotated[RunLogStore, Depends(get_logs)]


@dataclass(frozen=True)
class Auth:
    user: User
    session: UserSession


def current_auth(request: Request, db: Db) -> Auth:
    raw = request.cookies.get(SESSION_COOKIE)
    session = db.get(UserSession, token_digest(raw)) if raw else None
    if session is None or session.expires_at <= utcnow():
        raise ApiError(401, "UNAUTHENTICATED", "login required")
    user = db.get(User, session.user_id)
    if user is None or user.deleted_at is not None or user.status != "active":
        raise ApiError(401, "UNAUTHENTICATED", "login required")
    if request.method not in SAFE_METHODS:
        header = request.headers.get(CSRF_HEADER, "")
        if not constant_time_equals(header, session.csrf_token):
            raise ApiError(403, "CSRF_FAILED", "missing or invalid CSRF token")
    return Auth(user, session)


AnyAuth = Annotated[Auth, Depends(current_auth)]


def require_user(auth: AnyAuth) -> Auth:
    if auth.user.must_change_password:
        raise ApiError(403, "PASSWORD_CHANGE_REQUIRED", "change your password first")
    return auth


UserAuth = Annotated[Auth, Depends(require_user)]


def require_admin(auth: UserAuth) -> Auth:
    if not auth.user.is_platform_admin:
        raise ApiError(403, "FORBIDDEN", "platform administrator required")
    return auth


AdminAuth = Annotated[Auth, Depends(require_admin)]


def team_context(team: Annotated[str, Path()], auth: UserAuth, db: Db) -> TeamContext:
    """Non-members, deleted teams and unknown slugs are indistinguishable: 404."""
    row = db.scalars(select(Team).where(Team.slug == team, Team.deleted_at.is_(None))).first()
    member = (
        db.scalars(
            select(TeamMember).where(
                TeamMember.team_id == row.id, TeamMember.user_id == auth.user.id
            )
        ).first()
        if row is not None
        else None
    )
    if row is None or member is None:
        raise not_found("team")
    return TeamContext(db=db, team=row, user=auth.user, role=Role.parse(member.role))


Ctx = Annotated[TeamContext, Depends(team_context)]


def current_worker(request: Request, db: Db, settings: SettingsDep) -> Worker:
    try:
        version = int(request.headers.get(PROTOCOL_HEADER, "0"))
    except ValueError:
        version = 0
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    worker = (
        db.scalars(
            select(Worker).where(
                Worker.token_hash == token_digest(token), Worker.deleted_at.is_(None)
            )
        ).first()
        if scheme.lower() == "bearer" and token
        else None
    )
    if version not in SUPPORTED_PROTOCOL_VERSIONS:
        # A worker we know is told about; one we do not only gets the 426 (design §10.5).
        if worker is not None and worker.status != "disabled":
            try:
                worker_ops.incompatible(db, worker, version, settings)
                db.commit()
            except SQLAlchemyError:
                # E.g. two first requests both recording the fault: the 426 still holds.
                db.rollback()
                log.warning("cannot record worker_incompatible", exc_info=True)
        raise ApiError(426, "PROTOCOL_UNSUPPORTED", "worker protocol version is not supported")
    if worker is None:
        raise ApiError(401, "UNAUTHENTICATED", "invalid worker token")
    if worker.status == "disabled":
        raise ApiError(403, "WORKER_DISABLED", "worker is disabled")
    worker.last_seen_at = utcnow()
    worker.protocol_version = version
    return worker


WorkerDep = Annotated[Worker, Depends(current_worker)]
