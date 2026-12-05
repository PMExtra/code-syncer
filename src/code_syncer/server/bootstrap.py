"""Start-up tasks: initial administrator, password reset, built-in worker."""

from __future__ import annotations

import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from code_syncer.server import audit
from code_syncer.server.models import User, Worker
from code_syncer.server.security import (
    generate_password,
    generate_token,
    hash_password,
    token_digest,
)

BUILTIN_WORKER_NAME = "builtin"


def _live_user(db: Session, username: str) -> User | None:
    return db.scalars(
        select(User).where(User.username == username, User.deleted_at.is_(None))
    ).first()


def ensure_initial_admin(db: Session) -> tuple[str, str] | None:
    """Create an admin when no active platform admin exists (REQ-TEAM-03).

    Returns (username, password) when one was created.
    """
    exists = db.scalars(
        select(User).where(
            User.is_platform_admin.is_(True), User.status == "active", User.deleted_at.is_(None)
        )
    ).first()
    if exists is not None:
        return None
    username = "admin"
    while _live_user(db, username) is not None:
        username = f"admin-{secrets.token_hex(3)}"
    password = generate_password()
    user = User(
        username=username,
        display_name="Administrator",
        is_platform_admin=True,
        password_hash=hash_password(password),
        must_change_password=True,
    )
    db.add(user)
    db.flush()
    audit.record(db, "user.initial_admin", "user", user.id, after={"username": username})
    db.commit()
    return username, password


def reset_password(db: Session, username: str) -> str:
    user = _live_user(db, username)
    if user is None:
        raise LookupError(f"no such user: {username}")
    password = generate_password()
    user.password_hash = hash_password(password)
    user.must_change_password = True
    audit.record(db, "user.reset_password_cli", "user", user.id)
    db.commit()
    return password


def ensure_builtin_worker(db: Session) -> str:
    """all-in-one: (re)issue the built-in worker's token, kept in memory only (design §10.1)."""
    worker = db.scalars(
        select(Worker).where(Worker.builtin.is_(True), Worker.deleted_at.is_(None))
    ).first()
    if worker is None:
        worker = Worker(name=BUILTIN_WORKER_NAME, builtin=True, all_zones=True, zones=[])
        db.add(worker)
    token = generate_token()
    worker.token_hash = token_digest(token)
    db.commit()
    return token
