"""Team context: the only entry point to team-level data (design §5.2, ADR-0003).

Every team-level query goes through ``TeamContext`` so the team filter and the
soft-delete filter can never be forgotten. Foreign rows look like missing rows (404).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Protocol, TypeVar

from sqlalchemy import Select, select
from sqlalchemy.orm import Mapped, Session

from code_syncer.server.errors import ApiError, not_found
from code_syncer.server.models import Team, User


class Role(IntEnum):
    VIEWER = 1
    OPERATOR = 2
    MAINTAINER = 3
    OWNER = 4

    @classmethod
    def parse(cls, value: str) -> Role:
        return cls[value.upper()]

    @property
    def label(self) -> str:
        return self.name.lower()


class TeamOwned(Protocol):
    id: Mapped[str]
    team_id: Mapped[str]


T = TypeVar("T", bound=Any)


@dataclass(frozen=True)
class TeamContext:
    db: Session
    team: Team
    user: User
    role: Role

    @property
    def team_id(self) -> str:
        return self.team.id

    def require(self, role: Role) -> None:
        if self.role < role:
            raise ApiError(403, "FORBIDDEN", f"requires team role {role.label} or higher")

    def select(self, model: type[T], *, include_deleted: bool = False) -> Select[T]:
        stmt = select(model).where(model.team_id == self.team.id)
        if not include_deleted and hasattr(model, "deleted_at"):
            stmt = stmt.where(model.deleted_at.is_(None))
        return stmt

    def get(self, model: type[T], object_id: str, what: str | None = None) -> T:
        row = self.db.scalars(self.select(model).where(model.id == object_id)).first()
        if row is None:
            raise not_found(what or model.__name__)
        found: T = row
        return found
