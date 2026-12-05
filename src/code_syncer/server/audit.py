"""Operation audit (REQ-AUD-04). Secrets never enter before/after."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from code_syncer.server.models import AuditLog


def record(
    db: Session,
    action: str,
    object_type: str,
    object_id: str | None,
    *,
    actor_user_id: str | None = None,
    team_id: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    db.add(
        AuditLog(
            team_id=team_id,
            actor_user_id=actor_user_id,
            action=action,
            object_type=object_type,
            object_id=object_id,
            before=before,
            after=after,
        )
    )
