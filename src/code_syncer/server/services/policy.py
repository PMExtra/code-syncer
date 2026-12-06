"""Loading the facts for access and flow decisions (design §5.3, ADR-0010, ADR-0019)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from code_syncer.core.policy import Access, Remote, Violation, check, effective_access
from code_syncer.server.models import GitServer, GitServerTeamAccess, ZoneFlowPolicy


def flow_policies(db: Session, zone_ids: Iterable[str]) -> dict[tuple[str, str], str]:
    zones = set(zone_ids)
    if not zones:
        return {}
    return {
        (row.source_zone_id, row.target_zone_id): row.policy
        for row in db.execute(
            select(
                ZoneFlowPolicy.source_zone_id,
                ZoneFlowPolicy.target_zone_id,
                ZoneFlowPolicy.policy,
            ).where(
                ZoneFlowPolicy.source_zone_id.in_(zones),
                ZoneFlowPolicy.target_zone_id.in_(zones),
            )
        )
    }


def overrides(
    db: Session, team_ids: Iterable[str], server_ids: Iterable[str]
) -> dict[tuple[str, str], str]:
    """(team id, server id) -> access override."""
    teams, servers = set(team_ids), set(server_ids)
    if not teams or not servers:
        return {}
    return {
        (row.team_id, row.git_server_id): row.access
        for row in db.execute(
            select(
                GitServerTeamAccess.team_id,
                GitServerTeamAccess.git_server_id,
                GitServerTeamAccess.access,
            ).where(
                GitServerTeamAccess.team_id.in_(teams),
                GitServerTeamAccess.git_server_id.in_(servers),
            )
        )
    }


def team_access(db: Session, team_id: str, servers: Iterable[GitServer]) -> dict[str, Access]:
    """The team's effective access per live server; deleted servers are hidden."""
    live = [s for s in servers if s.deleted_at is None]
    found = overrides(db, [team_id], [s.id for s in live])
    return {s.id: effective_access(s.default_access, found.get((team_id, s.id))) for s in live}


def check_remotes(db: Session, team_id: str, remotes: list[dict[str, Any]]) -> list[Violation]:
    """Evaluate the enabled remotes of a job (dicts with name, role, git_server_id,
    enabled) as they would run for ``team_id``."""
    enabled = [r for r in remotes if r["enabled"]]
    ids = {str(r["git_server_id"]) for r in enabled}
    servers = list(db.scalars(select(GitServer).where(GitServer.id.in_(ids)))) if ids else []
    access = team_access(db, team_id, servers)
    zones = {s.id: s.zone_id for s in servers if s.deleted_at is None}
    return check(
        [Remote(r["name"], r["role"], str(r["git_server_id"])) for r in enabled],
        access,
        zones,
        flow_policies(db, zones.values()),
    )
