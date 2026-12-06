"""Access levels and zone flow policy (design §5.3, ADR-0010, ADR-0019).

Pure functions: the Server loads the facts and evaluates them here, both when a job is
saved and when its run is claimed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import IntEnum


class Access(IntEnum):
    HIDDEN = 0
    VISIBLE = 1
    READ = 2
    WRITE = 3

    @classmethod
    def parse(cls, value: str) -> Access:
        return cls[value.upper()]

    @property
    def label(self) -> str:
        return self.name.lower()


ALLOW = "allow"
DENY = "deny"


def effective_access(default: str, override: str | None) -> Access:
    """A team's access to a server: its override if any, else the server default."""
    return Access.parse(override if override is not None else default)


def flow(source_zone: str, target_zone: str, policies: Mapping[tuple[str, str], str]) -> str:
    """Within a zone flows are allowed unless configured; across zones denied."""
    configured = policies.get((source_zone, target_zone))
    if configured is not None:
        return configured
    return ALLOW if source_zone == target_zone else DENY


@dataclass(frozen=True)
class Remote:
    name: str
    role: str  # source / target
    server_id: str


@dataclass(frozen=True)
class Violation:
    remote: str
    message: str
    source: str | None = None  # for flow violations: the source remote's name


def check(
    remotes: Iterable[Remote],
    access: Mapping[str, Access],
    zones: Mapping[str, str],
    policies: Mapping[tuple[str, str], str],
) -> list[Violation]:
    """Every violation of the enabled remotes of one job, in a stable order.

    ``access`` and ``zones`` are keyed by server id; a server missing from them is
    treated as hidden (deleted or unknown).
    """
    remotes = list(remotes)
    found: list[Violation] = []
    for remote in remotes:
        level = access.get(remote.server_id, Access.HIDDEN)
        needed = Access.WRITE if remote.role == "target" else Access.READ
        if level == Access.HIDDEN:
            # Hidden servers look absent to the team (ADR-0019).
            found.append(Violation(remote.name, f"remote {remote.name}: unknown git server"))
        elif level < needed:
            found.append(
                Violation(
                    remote.name,
                    f"remote {remote.name} needs {needed.label} access to its git server,"
                    f" the team has {level.label}",
                )
            )
    for source in (r for r in remotes if r.role == "source"):
        for target in (r for r in remotes if r.role == "target"):
            src_zone, dst_zone = zones.get(source.server_id), zones.get(target.server_id)
            if src_zone is None or dst_zone is None:
                continue  # an unknown server is already reported above
            if flow(src_zone, dst_zone, policies) != ALLOW:
                found.append(
                    Violation(
                        target.name,
                        f"zone flow policy denies {source.name} -> {target.name}",
                        source=source.name,
                    )
                )
    return found
