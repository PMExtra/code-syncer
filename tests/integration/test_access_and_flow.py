"""Access levels and zone flow policies end to end (REQ-SRV-04, REQ-ZONE-01, design §5.3,
ADR-0010, ADR-0019)."""

from __future__ import annotations

import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from code_syncer.core.protocol import PROTOCOL_HEADER, PROTOCOL_VERSION
from code_syncer.server.models import AuditLog, ZoneFlowPolicy
from code_syncer.server.services import runs as run_service
from tests.integration.conftest import Platform

ADMIN = "/api/v1/admin"
ALPHA = "/api/v1/teams/alpha"


class World:
    """Zones ``inner`` and ``outer``; servers ``src`` and ``dst`` in inner, ``ext`` in
    outer; one credential per server; all servers default to write."""

    def __init__(self, p: Platform) -> None:
        self.p = p
        self.zone = {
            name: p.api.post(f"{ADMIN}/zones", {"name": name}, expect=201)["id"]
            for name in ("inner", "outer")
        }
        self.server: dict[str, str] = {}
        self.cred: dict[str, str] = {}
        for name, zone in (("src", "inner"), ("dst", "inner"), ("ext", "outer")):
            self.server[name] = p.api.post(
                f"{ADMIN}/git-servers",
                {
                    "name": name,
                    "provider": "generic",
                    "http_url": f"http://{name}.invalid",
                    "zone_id": self.zone[zone],
                    "default_access": "write",
                },
                expect=201,
            )["id"]
            self.cred[name] = p.api.post(
                f"{ALPHA}/credentials",
                {
                    "name": name,
                    "git_server_id": self.server[name],
                    "kind": "token",
                    "username": "u",
                    "secret": "s",
                },
                expect=201,
            )["id"]

    def access(self, server: str, level: str) -> None:
        self.p.api.put(
            f"{ADMIN}/git-servers/{self.server[server]}/team-access",
            {"team": "alpha", "access": level},
        )

    def policy(self, source: str, target: str, policy: str) -> dict[str, Any]:
        out: dict[str, Any] = self.p.api.put(
            f"{ADMIN}/zone-flow-policies",
            {
                "source_zone_id": self.zone[source],
                "target_zone_id": self.zone[target],
                "policy": policy,
            },
        )
        return out

    def job_body(self, name: str, *targets: str) -> dict[str, Any]:
        def remote(rname: str, role: str, server: str) -> dict[str, Any]:
            return {
                "name": rname,
                "role": role,
                "git_server_id": self.server[server],
                "repo_path": f"{name}-{rname}.git",
                "credential_id": self.cred[server],
            }

        return {
            "name": name,
            "rules": [{"source_pattern": "refs/heads/*"}],
            "remotes": [remote("src", "source", "src")] + [remote(t, "target", t) for t in targets],
        }

    def save(self, name: str, *targets: str, expect: int = 201) -> Any:
        return self.p.api.post(f"{ALPHA}/jobs", self.job_body(name, *targets), expect=expect)


@pytest.fixture
def world(platform: Platform, master_key_env: str) -> World:
    return World(platform)


def test_team_server_list_follows_access(world: World) -> None:
    """REQ-SRV-04: hidden servers are left out; the rest carry the team's level."""
    p = world.p
    world.access("dst", "visible")
    world.access("ext", "hidden")
    listed = {s["name"]: s["access"] for s in p.api.get(f"{ALPHA}/git-servers")["items"]}
    assert listed == {"src": "write", "dst": "visible"}


def test_credentials_need_read_access(world: World) -> None:
    """ADR-0019: no credential for a server below read; downgraded ones stay listed."""
    p = world.p
    body = {"git_server_id": world.server["dst"], "kind": "token", "username": "u", "secret": "s"}
    world.access("dst", "hidden")
    r = p.api.post(f"{ALPHA}/credentials", {**body, "name": "a"}, expect=422)
    assert r["message"] == "unknown git server"
    world.access("dst", "visible")
    r = p.api.post(f"{ALPHA}/credentials", {**body, "name": "b"}, expect=422)
    assert "read" in r["message"]
    usable = {c["name"]: c["usable"] for c in p.api.get(f"{ALPHA}/credentials")["items"]}
    assert usable == {"src": True, "dst": False, "ext": True}
    assert p.api.get(f"{ALPHA}/credentials/{world.cred['dst']}")["usable"] is False
    world.access("dst", "read")
    p.api.post(f"{ALPHA}/credentials", {**body, "name": "c"}, expect=201)
    assert p.api.get(f"{ALPHA}/credentials/{world.cred['dst']}")["usable"] is True


def test_req_zone_01_job_save_checks_access_and_flow(world: World) -> None:
    """Design §5.3: 422 naming each failing remote or pair."""
    world.save("same-zone", "dst")

    world.access("dst", "read")
    r = world.save("read-target", "dst", expect=422)
    assert r["details"]["violations"][0]["remote"] == "dst"
    assert "write" in r["message"]

    world.access("src", "visible")
    world.access("dst", "write")
    r = world.save("visible-source", "dst", expect=422)
    assert r["details"]["violations"][0]["remote"] == "src"

    world.access("src", "read")  # read is enough for a source
    world.save("read-source", "dst")

    r = world.save("cross-zone", "dst", "ext", expect=422)
    assert r["details"]["violations"] == [
        {"remote": "ext", "source": "src", "message": "zone flow policy denies src -> ext"}
    ]
    world.policy("inner", "outer", "allow")
    world.save("cross-zone", "dst", "ext")

    world.access("ext", "hidden")
    r = world.save("hidden", "ext", expect=422)
    assert r["message"] == "unknown git server"


def _status(p: Platform, run_id: str) -> tuple[str, str | None, str | None]:
    run = p.api.get(f"{ALPHA}/runs/{run_id}")
    return run["status"], run["error_code"], run["error_message"]


def test_req_zone_01_tightened_policy_stops_existing_jobs_at_claim(world: World) -> None:
    """ADR-0010/0019: the run ends POLICY_DENIED and is never handed to a worker."""
    p = world.p
    world.policy("inner", "outer", "allow")
    job = world.save("j", "dst", "ext")["job"]["id"]

    world.access("src", "visible")
    run = p.api.post(f"{ALPHA}/jobs/{job}/sync", {}, expect=202)["run_id"]
    assert p.agent.client.claim(1) == []
    status, code, message = _status(p, run)
    assert (status, code) == ("failed", "POLICY_DENIED")
    assert message is not None and "src needs read" in message

    world.access("src", "read")
    world.policy("inner", "outer", "deny")
    run = p.api.post(f"{ALPHA}/jobs/{job}/sync", {}, expect=202)["run_id"]
    assert p.agent.client.claim(1) == []
    assert _status(p, run)[1:] == ("POLICY_DENIED", "zone flow policy denies src -> ext")
    assert p.api.get(f"{ALPHA}/jobs/{job}")["health"] == "failing"

    world.policy("inner", "outer", "allow")
    run = p.api.post(f"{ALPHA}/jobs/{job}/sync", {}, expect=202)["run_id"]
    assert [s.run_id for s in p.agent.client.claim(1)] == [run]


def test_a_denied_run_ends_even_for_a_worker_outside_its_zones(world: World) -> None:
    """Otherwise a run whose zones no worker covers would wait in the queue forever."""
    p = world.p
    job = world.save("j", "dst")["job"]["id"]
    world.access("dst", "read")
    run = p.api.post(f"{ALPHA}/jobs/{job}/sync", {}, expect=202)["run_id"]
    token = p.api.post(f"{ADMIN}/workers", {"name": "nowhere"}, expect=201)["token"]
    r = TestClient(p.app).post(
        "/worker/v1/claim",
        json={"max_runs": 1},
        headers={"Authorization": f"Bearer {token}", PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
    )
    assert r.status_code == 200 and r.json()["runs"] == []
    assert _status(p, run)[:2] == ("failed", "POLICY_DENIED")


def test_admin_manages_overrides_and_flow_policies(world: World) -> None:
    p = world.p
    world.access("dst", "read")
    world.access("dst", "visible")
    base = f"{ADMIN}/git-servers/{world.server['dst']}/team-access"
    [row] = p.api.get(base)["items"]
    assert (row["team"], row["access"]) == ("alpha", "visible")
    p.api.put(base, {"team": "nope", "access": "read"}, expect=404)
    p.api.put(base, {"team": "alpha", "access": "admin"}, expect=422)
    p.api.call("DELETE", f"{base}/{row['team_id']}", expect=204)
    p.api.call("DELETE", f"{base}/{row['team_id']}", expect=404)
    assert p.api.get(base)["items"] == []

    allow = world.policy("inner", "outer", "allow")
    deny = world.policy("inner", "outer", "deny")
    assert allow["id"] == deny["id"] and deny["policy"] == "deny"
    p.api.put(
        f"{ADMIN}/zone-flow-policies",
        {"source_zone_id": world.zone["inner"], "target_zone_id": "nope", "policy": "allow"},
        expect=404,
    )
    p.api.put(
        f"{ADMIN}/zone-flow-policies",
        {
            "source_zone_id": world.zone["inner"],
            "target_zone_id": world.zone["outer"],
            "policy": "approval",  # P1 (REQ-ZONE-02)
        },
        expect=422,
    )
    assert [r["policy"] for r in p.api.get(f"{ADMIN}/zone-flow-policies")["items"]] == ["deny"]
    p.api.call("DELETE", f"{ADMIN}/zone-flow-policies/{deny['id']}", expect=204)
    assert p.api.get(f"{ADMIN}/zone-flow-policies")["items"] == []

    with p.app.state.sessionmaker() as db:
        actions = list(
            db.scalars(
                select(AuditLog.action)
                .where(AuditLog.action.like("%access%") | AuditLog.action.like("zone_flow%"))
                .order_by(AuditLog.created_at, AuditLog.id)
            )
        )
    assert actions == [
        "git_server.team_access.set",
        "git_server.team_access.set",
        "git_server.team_access.remove",
        "zone_flow_policy.set",
        "zone_flow_policy.set",
        "zone_flow_policy.remove",
    ]


def test_deleting_a_zone_removes_its_flow_policies(world: World) -> None:
    p = world.p
    spare = p.api.post(f"{ADMIN}/zones", {"name": "spare"}, expect=201)["id"]
    world.zone["spare"] = spare
    world.policy("inner", "spare", "allow")
    world.policy("spare", "outer", "allow")
    world.policy("inner", "outer", "allow")
    p.api.call("DELETE", f"{ADMIN}/zones/{spare}", expect=204)
    with p.app.state.sessionmaker() as db:
        left = db.scalars(select(ZoneFlowPolicy)).all()
    assert [(r.source_zone_id, r.target_zone_id) for r in left] == [
        (world.zone["inner"], world.zone["outer"])
    ]
    with p.app.state.sessionmaker() as db:
        before = db.scalars(select(AuditLog.before).where(AuditLog.action == "zone.delete")).one()
    assert before is not None
    assert sorted(
        (f["source_zone_id"], f["target_zone_id"], f["policy"]) for f in before["flow_policies"]
    ) == sorted([(world.zone["inner"], spare, "allow"), (spare, world.zone["outer"], "allow")])


def test_denial_is_confirmed_on_fresh_policy_facts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy relaxed after the claim chunk was loaded must not fail the run."""
    p = world.p
    world.policy("inner", "outer", "allow")
    job = world.save("j", "ext")["job"]["id"]
    deny = world.policy("inner", "outer", "deny")
    run = p.api.post(f"{ALPHA}/jobs/{job}/sync", {}, expect=202)["run_id"]
    load = run_service._ClaimContext.load
    calls: list[int] = []

    def load_then_relax(db: Any, candidates: Any) -> Any:
        context = load(db, candidates)
        if not calls:  # the admin allows the flow right after the chunk was read
            with p.app.state.sessionmaker() as other:
                policy = other.get(ZoneFlowPolicy, deny["id"])
                assert policy is not None
                policy.policy = "allow"
                other.commit()
        calls.append(1)
        return context

    monkeypatch.setattr(run_service._ClaimContext, "load", load_then_relax)
    assert [s.run_id for s in p.agent.client.claim(1)] == [run]


def test_concurrent_puts_of_one_flow_policy_both_succeed(world: World) -> None:
    """Both requests lock the two zones first, so the second sees the first's row."""
    p = world.p
    barrier = threading.Barrier(2)
    statuses: list[int] = []

    def put(policy: str) -> None:
        barrier.wait(timeout=10)
        r = p.api.client.put(
            f"{ADMIN}/zone-flow-policies",
            json={
                "source_zone_id": world.zone["inner"],
                "target_zone_id": world.zone["outer"],
                "policy": policy,
            },
            headers={"X-CSRF-Token": p.api.csrf},
        )
        statuses.append(r.status_code)

    threads = [threading.Thread(target=put, args=(x,)) for x in ("allow", "deny")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert statuses == [200, 200]
    assert len(p.api.get(f"{ADMIN}/zone-flow-policies")["items"]) == 1
