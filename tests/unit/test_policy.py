"""Access levels and flow policy (REQ-SRV-04, REQ-ZONE-01, ADR-0010, ADR-0019)."""

from __future__ import annotations

from code_syncer.core.policy import ALLOW, DENY, Access, Remote, check, effective_access, flow

SRC = Remote("src", "source", "s1")
DST = Remote("dst", "target", "s2")
ZONES = {"s1": "inner", "s2": "inner", "s3": "outer"}


def test_effective_access_prefers_the_team_override() -> None:
    assert effective_access("write", None) is Access.WRITE
    assert effective_access("write", "visible") is Access.VISIBLE
    assert effective_access("hidden", "read") is Access.READ


def test_flow_defaults_allow_within_a_zone_and_deny_across() -> None:
    assert flow("a", "a", {}) == ALLOW
    assert flow("a", "b", {}) == DENY
    assert flow("a", "b", {("a", "b"): ALLOW}) == ALLOW
    assert flow("a", "a", {("a", "a"): DENY}) == DENY
    assert flow("b", "a", {("a", "b"): ALLOW}) == DENY  # directional


def test_req_srv_04_source_needs_read_and_target_write() -> None:
    write = {"s1": Access.WRITE, "s2": Access.WRITE}
    assert check([SRC, DST], write, ZONES, {}) == []
    assert check([SRC, DST], {"s1": Access.READ, "s2": Access.WRITE}, ZONES, {}) == []
    [v] = check([SRC, DST], {"s1": Access.VISIBLE, "s2": Access.WRITE}, ZONES, {})
    assert (v.remote, "read" in v.message, "visible" in v.message) == ("src", True, True)
    [v] = check([SRC, DST], {"s1": Access.WRITE, "s2": Access.READ}, ZONES, {})
    assert v.remote == "dst" and "write" in v.message


def test_hidden_or_unknown_servers_look_absent() -> None:
    for access in ({"s1": Access.WRITE, "s2": Access.HIDDEN}, {"s1": Access.WRITE}):
        [v] = check([SRC, DST], access, ZONES, {})
        assert v.message == "remote dst: unknown git server"


def test_req_zone_01_every_source_target_pair_is_checked() -> None:
    out = Remote("out", "target", "s3")
    access = {"s1": Access.WRITE, "s2": Access.WRITE, "s3": Access.WRITE}
    [v] = check([SRC, DST, out], access, ZONES, {})
    assert (v.remote, v.source) == ("out", "src")
    assert check([SRC, DST, out], access, ZONES, {("inner", "outer"): ALLOW}) == []
    found = check([SRC, DST], access, ZONES, {("inner", "inner"): DENY})
    assert [(v.remote, v.source) for v in found] == [("dst", "src")]
