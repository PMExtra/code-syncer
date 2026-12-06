"""Login, logout, password change, current user (REQ-TEAM-03)."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from datetime import timedelta

from fastapi import APIRouter, Request, Response
from sqlalchemy import select

from code_syncer.server import audit
from code_syncer.server.deps import SESSION_COOKIE, AnyAuth, Db, SettingsDep
from code_syncer.server.errors import ApiError
from code_syncer.server.models import Team, TeamMember, User, UserSession, utcnow
from code_syncer.server.schemas import (
    LoginIn,
    MeOut,
    PasswordChangeIn,
    TeamMembershipOut,
    UserOut,
)
from code_syncer.server.security import (
    generate_token,
    hash_password,
    token_digest,
    verify_password,
)

router = APIRouter(prefix="/api/v1", tags=["auth"])

MAX_FAILURES = 5
FAILURE_WINDOW = 300.0
MAX_TRACKED_KEYS = 10_000
SWEEP_INTERVAL = 1.0
_failures: dict[bytes, deque[float]] = {}
_failures_lock = threading.Lock()
_last_sweep = 0.0


def _throttle_key(username: str) -> bytes:
    """Fixed-size key, so the table's memory is bounded whatever is submitted."""
    return hashlib.sha256(username.lower().encode()).digest()


def _expire(key: bytes, now: float) -> deque[float] | None:
    """Drop failures older than the window; forget keys that have none left."""
    q = _failures.get(key)
    if q is None:
        return None
    while q and now - q[0] > FAILURE_WINDOW:
        q.popleft()
    if not q:
        del _failures[key]
        return None
    return q


def _table_full(now: float) -> bool:
    """Whether no further account can be tracked, after forgetting expired ones."""
    global _last_sweep
    if len(_failures) < MAX_TRACKED_KEYS:
        return False
    if now - _last_sweep >= SWEEP_INTERVAL:
        _last_sweep = now
        for other in list(_failures):
            _expire(other, now)
    return len(_failures) >= MAX_TRACKED_KEYS


def _throttled(key: bytes) -> bool:
    now = time.monotonic()
    with _failures_lock:
        q = _expire(key, now)
        if q is not None:
            return len(q) >= MAX_FAILURES
        # Entries are never evicted while their failures count, or a flood of bogus
        # usernames would lift a lockout. When the table is full, accounts that cannot
        # be tracked are refused instead of being left unprotected.
        return _table_full(now)


def _record_failure(key: bytes) -> None:
    now = time.monotonic()
    with _failures_lock:
        if key not in _failures and _table_full(now):
            return
        _failures.setdefault(key, deque(maxlen=MAX_FAILURES)).append(now)


def _me(db: Db, user: User, csrf: str) -> MeOut:
    rows = db.execute(
        select(Team, TeamMember.role)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(TeamMember.user_id == user.id, Team.deleted_at.is_(None))
        .order_by(Team.slug)
    ).all()
    return MeOut(
        user=UserOut.model_validate(user),
        teams=[
            TeamMembershipOut.model_validate({"slug": t.slug, "name": t.name, "role": role})
            for t, role in rows
        ],
        csrf_token=csrf,
    )


@router.post("/auth/login")
def login(
    body: LoginIn, request: Request, response: Response, db: Db, settings: SettingsDep
) -> MeOut:
    key = _throttle_key(body.username)
    if _throttled(key):
        raise ApiError(429, "TOO_MANY_ATTEMPTS", "too many failed logins; try again later")
    user = db.scalars(
        select(User).where(User.username == body.username, User.deleted_at.is_(None))
    ).first()
    if (
        user is None
        or user.status != "active"
        or not verify_password(user.password_hash, body.password)
    ):
        _record_failure(key)
        if user is not None:
            # Only existing accounts: random usernames must not flood the audit (D4).
            reason = "disabled" if user.status != "active" else "bad_password"
            audit.record(
                db,
                "user.login_failed",
                "user",
                user.id,
                after={"reason": reason},
            )
            db.commit()
        raise ApiError(401, "INVALID_CREDENTIALS", "invalid username or password")
    raw = generate_token()
    csrf = generate_token()
    db.add(
        UserSession(
            id=token_digest(raw),
            user_id=user.id,
            csrf_token=csrf,
            expires_at=utcnow() + timedelta(hours=settings.session_hours),
        )
    )
    audit.record(db, "user.login", "user", user.id, actor_user_id=user.id)
    db.commit()
    response.set_cookie(
        SESSION_COOKIE,
        raw,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        max_age=settings.session_hours * 3600,
        path="/",
    )
    return _me(db, user, csrf)


@router.post("/auth/logout", status_code=204)
def logout(auth: AnyAuth, response: Response, db: Db) -> None:
    db.delete(auth.session)
    db.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")


@router.post("/auth/password", status_code=204)
def change_password(body: PasswordChangeIn, auth: AnyAuth, db: Db) -> None:
    user = auth.user
    if not verify_password(user.password_hash, body.old_password):
        raise ApiError(422, "INVALID_CREDENTIALS", "old password is wrong")
    if body.old_password == body.new_password:
        raise ApiError(422, "VALIDATION_FAILED", "new password must differ from the old one")
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    audit.record(db, "user.change_password", "user", user.id, actor_user_id=user.id)
    db.commit()


@router.get("/me")
def me(auth: AnyAuth, db: Db) -> MeOut:
    if auth.user.must_change_password:
        raise ApiError(403, "PASSWORD_CHANGE_REQUIRED", "change your password first")
    return _me(db, auth.user, auth.session.csrf_token)
