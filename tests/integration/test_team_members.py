"""Team members managed by owners, and run metadata for admins (REQ-TEAM-02, design §5.1)."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from sqlalchemy import select

from code_syncer.server.errors import ApiError
from code_syncer.server.models import AuditLog, Team, TeamMember, User
from code_syncer.server.services import members as member_service
from tests.integration.conftest import Api, Platform
from tests.integration.test_team_authz import _member

ALPHA = "/api/v1/teams/alpha"


def test_owner_adds_changes_and_removes_members(platform: Platform) -> None:
    """REQ-TEAM-02: owners manage members of existing users; changes are audited."""
    p = platform
    bob = p.api.post("/api/v1/admin/users", {"username": "bob"}, expect=201)["user"]
    added = p.api.put(f"{ALPHA}/members", {"username": "bob", "role": "viewer"})
    assert added == {"user_id": bob["id"], "username": "bob", "role": "viewer"}
    p.api.put(f"{ALPHA}/members", {"username": "bob", "role": "maintainer"})
    roles = {m["username"]: m["role"] for m in p.api.get(f"{ALPHA}/members")["items"]}
    assert roles == {"admin": "owner", "bob": "maintainer"}

    r = p.api.put(f"{ALPHA}/members", {"username": "nobody", "role": "viewer"}, expect=422)
    assert r["error_code"] == "VALIDATION_FAILED"

    p.api.call("DELETE", f"{ALPHA}/members/{bob['id']}", expect=204)
    p.api.call("DELETE", f"{ALPHA}/members/{bob['id']}", expect=404)
    assert [m["username"] for m in p.api.get(f"{ALPHA}/members")["items"]] == ["admin"]

    with p.app.state.sessionmaker() as db:
        actions = [
            (a.action, (a.before or {}).get("role"), (a.after or {}).get("role"))
            for a in db.scalars(
                select(AuditLog)
                .where(AuditLog.object_id == bob["id"], AuditLog.object_type == "team_member")
                .order_by(AuditLog.created_at, AuditLog.id)
            )
        ]
    assert actions == [
        ("team.member.set", None, "viewer"),
        ("team.member.set", "viewer", "maintainer"),
        ("team.member.remove", "maintainer", None),
    ]


def test_a_team_keeps_at_least_one_owner(platform: Platform) -> None:
    """REQ-TEAM-02: owners cannot demote or remove the last owner; admins can repair."""
    p = platform
    me = p.api.get("/api/v1/me")["user"]
    r = p.api.put(f"{ALPHA}/members", {"username": "admin", "role": "viewer"}, expect=422)
    assert "owner" in r["message"]
    p.api.call("DELETE", f"{ALPHA}/members/{me['id']}", expect=422)

    carol: Api = _member(p, "carol", "alpha", "owner")
    carol.put(f"{ALPHA}/members", {"username": "admin", "role": "viewer"})
    r = carol.put(f"{ALPHA}/members", {"username": "carol", "role": "viewer"}, expect=422)
    assert "owner" in r["message"]

    # Platform admins manage membership outside the team and are not bound by the rule.
    p.api.call("DELETE", f"/api/v1/admin/teams/alpha/members/{me['id']}", expect=204)
    carol_id = carol.get("/api/v1/me")["user"]["id"]
    p.api.call("DELETE", f"/api/v1/admin/teams/alpha/members/{carol_id}", expect=204)
    assert p.api.get("/api/v1/admin/teams/alpha/members")["items"] == []
    p.api.call("DELETE", f"/api/v1/admin/teams/alpha/members/{carol_id}", expect=404)


def test_deleted_users_do_not_count_as_owners(platform: Platform) -> None:
    """A soft-deleted owner cannot sign in, so they cannot keep the team managed."""
    p = platform
    _member(p, "dave", "alpha", "owner")
    with p.app.state.sessionmaker() as db:
        dave = db.scalars(select(User).where(User.username == "dave")).one()
        dave.deleted_at = dave.created_at
        db.commit()
    p.api.put(f"{ALPHA}/members", {"username": "admin", "role": "viewer"}, expect=422)


def test_concurrent_demotions_leave_an_owner(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two owners demoting each other at once: the team row lock lets one through, and
    the other, no longer an owner when it gets the lock, is refused."""
    p = platform
    count_owners = member_service._owners_after

    def slow_count(*args: Any) -> int:
        result = count_owners(*args)
        time.sleep(0.3)  # widen the window between the check and the write
        return result

    monkeypatch.setattr(member_service, "_owners_after", slow_count)
    _member(p, "erin", "alpha", "owner")
    barrier = threading.Barrier(2)
    outcomes: list[Any] = [None, None]

    def demote(i: int, username: str) -> None:
        with p.app.state.sessionmaker() as db:
            team = db.scalars(select(Team).where(Team.slug == "alpha")).one()
            actor = db.scalars(select(User).where(User.username != username)).first()
            assert actor is not None
            barrier.wait(timeout=10)
            try:
                member_service.set_member(
                    db, team, username, "viewer", actor_user_id=actor.id, keep_owner=True
                )
                db.commit()
                outcomes[i] = "ok"
            except ApiError as exc:
                db.rollback()
                outcomes[i] = exc.status

    threads = [
        threading.Thread(target=demote, args=(0, "admin")),
        threading.Thread(target=demote, args=(1, "erin")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(outcomes, key=str) == [403, "ok"]
    with p.app.state.sessionmaker() as db:
        owners = db.scalars(
            select(TeamMember)
            .join(Team, Team.id == TeamMember.team_id)
            .where(Team.slug == "alpha", TeamMember.role == "owner")
        ).all()
    assert len(owners) == 1


def test_admin_runs_show_status_metadata_of_all_teams(
    platform: Platform, master_key_env: str
) -> None:
    """REQ-TEAM-02, design §5.1: status, error and names; no results, logs or config."""
    p = platform
    beta = p.api.post("/api/v1/admin/teams", {"slug": "beta", "name": "Beta"}, expect=201)
    zone = p.api.post("/api/v1/admin/zones", {"name": "z"}, expect=201)
    server = p.api.post(
        "/api/v1/admin/git-servers",
        {
            "name": "git",
            "provider": "generic",
            "http_url": "http://git.invalid",
            "zone_id": zone["id"],
            "default_access": "write",
        },
        expect=201,
    )
    cred = p.api.post(
        f"{ALPHA}/credentials",
        {
            "name": "c",
            "git_server_id": server["id"],
            "kind": "token",
            "username": "u",
            "secret": "s",
        },
        expect=201,
    )
    runs = []
    for name in ("first", "second", "third"):
        job = p.api.post(
            f"{ALPHA}/jobs",
            {
                "name": name,
                "rules": [{"source_pattern": "refs/heads/*"}],
                "remotes": [
                    {
                        "name": n,
                        "role": role,
                        "git_server_id": server["id"],
                        "repo_path": f"{name}-{n}.git",
                        "credential_id": cred["id"],
                    }
                    for n, role in (("s", "source"), ("d", "target"))
                ],
            },
            expect=201,
        )["job"]
        runs.append(p.api.post(f"{ALPHA}/jobs/{job['id']}/sync", {}, expect=202)["run_id"])
    p.api.post(f"{ALPHA}/runs/{runs[0]}/cancel", expect=202)

    page = p.api.get("/api/v1/admin/runs?limit=2")
    assert [r["id"] for r in page["items"]] == runs[:0:-1]
    rest = p.api.get(f"/api/v1/admin/runs?limit=2&cursor={page['next_cursor']}")
    assert [r["id"] for r in rest["items"]] == [runs[0]] and rest["next_cursor"] is None
    first = rest["items"][0]
    assert set(first) == {
        "id",
        "team_id",
        "team",
        "team_deleted",
        "job_id",
        "job_name",
        "status",
        "error_code",
        "error_message",
        "worker",
        "created_at",
        "started_at",
        "finished_at",
        "queue_reason",
    }
    assert (first["team"], first["team_deleted"], first["job_name"], first["status"]) == (
        "alpha",
        False,
        "first",
        "canceled",
    )

    canceled = p.api.get("/api/v1/admin/runs?status=canceled")["items"]
    assert [r["id"] for r in canceled] == [runs[0]]
    assert p.api.get(f"/api/v1/admin/runs?team_id={beta['id']}")["items"] == []
    assert len(p.api.get(f"/api/v1/admin/runs?team_id={first['team_id']}")["items"]) == 3
    p.api.get("/api/v1/admin/runs?status=cancelled", expect=422)
    p.api.get("/api/v1/admin/runs?cursor=garbage", expect=422)

    # Team members who are not platform admins cannot see it.
    viewer = _member(p, "vic", "alpha", "viewer")
    viewer.get("/api/v1/admin/runs", expect=403)
