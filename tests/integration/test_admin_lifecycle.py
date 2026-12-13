"""Platform admin CRUD and soft deletion (REQ-AUD-06, REQ-TEAM-02, design §4.3, §10.1)."""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select

from code_syncer.core.protocol import PROTOCOL_HEADER, PROTOCOL_VERSION
from code_syncer.server.api import admin as admin_api
from code_syncer.server.errors import ApiError
from code_syncer.server.models import (
    AuditLog,
    Run,
    SyncJob,
    Team,
    TeamMember,
    User,
    Worker,
    utcnow,
)
from code_syncer.server.schemas import JobIn
from code_syncer.server.services import jobs as job_service
from code_syncer.server.services import platform as platform_service
from code_syncer.server.team_scope import Role, TeamContext
from tests.integration.conftest import Api, Platform
from tests.integration.test_team_authz import _member

ADMIN = "/api/v1/admin"
ALPHA = "/api/v1/teams/alpha"


def _actions(p: Platform, object_id: str) -> list[str]:
    with p.app.state.sessionmaker() as db:
        return list(
            db.scalars(
                select(AuditLog.action)
                .where(AuditLog.object_id == object_id, AuditLog.action.not_like("user.login%"))
                .order_by(AuditLog.created_at, AuditLog.id)
            )
        )


def _zone_and_server(p: Platform, zone: str = "z", server: str = "git") -> tuple[str, str]:
    z = p.api.post(f"{ADMIN}/zones", {"name": zone}, expect=201)
    s = p.api.post(
        f"{ADMIN}/git-servers",
        {
            "name": server,
            "provider": "generic",
            "http_url": "http://git.invalid",
            "zone_id": z["id"],
            "default_access": "write",
        },
        expect=201,
    )
    return z["id"], s["id"]


def _credential(api: Api, team_path: str, server_id: str, name: str = "c") -> str:
    cred = api.post(
        f"{team_path}/credentials",
        {"name": name, "git_server_id": server_id, "kind": "token", "username": "u", "secret": "s"},
        expect=201,
    )
    return str(cred["id"])


def _job(api: Api, team_path: str, server_id: str, cred_id: str, name: str = "j") -> str:
    out = api.post(
        f"{team_path}/jobs",
        {
            "name": name,
            "rules": [{"source_pattern": "refs/heads/*"}],
            "remotes": [
                {
                    "name": n,
                    "role": role,
                    "git_server_id": server_id,
                    "repo_path": f"{name}-{n}.git",
                    "credential_id": cred_id,
                }
                for n, role in (("s", "source"), ("d", "target"))
            ],
        },
        expect=201,
    )
    return str(out["job"]["id"])


def test_every_admin_route_requires_a_platform_admin(platform: Platform) -> None:
    """REQ-TEAM-02: team owners are not platform admins; every admin route says 403."""
    owner = _member(platform, "olive", "alpha", "owner")
    for route in admin_api.router.routes:
        assert isinstance(route, APIRoute)
        path = route.path.replace("{slug}", "alpha")
        for name in route.param_convertors:
            path = path.replace(f"{{{name}}}", "x")
        for method in route.methods or ():
            r = owner.client.request(method, path, headers={"X-CSRF-Token": owner.csrf}, json={})
            assert (r.status_code, r.json()["error_code"]) == (403, "FORBIDDEN"), (method, path)


# ---- users ---------------------------------------------------------------------------


def test_admin_edits_disables_and_resets_users(platform: Platform) -> None:
    p = platform
    bob = _member(p, "bob", "alpha", "viewer")
    bob_id = bob.get("/api/v1/me")["user"]["id"]

    out = p.api.call(
        "PATCH", f"{ADMIN}/users/{bob_id}", 200, json={"display_name": "Bob", "email": "b@x"}
    )
    assert (out["display_name"], out["email"]) == ("Bob", "b@x")
    p.api.call("PATCH", f"{ADMIN}/users/{bob_id}", 422, json={"display_name": None})

    # Disabling signs the user out and refuses new logins.
    p.api.call("PATCH", f"{ADMIN}/users/{bob_id}", 200, json={"status": "disabled"})
    bob.get("/api/v1/me", expect=401)
    p.api.call("PATCH", f"{ADMIN}/users/{bob_id}", 200, json={"status": "active"})
    bob.login("bob", "bob pass 1234")

    # A reset signs the user out and issues a one-time password.
    password = p.api.post(f"{ADMIN}/users/{bob_id}/password", expect=200)["password"]
    bob.get("/api/v1/me", expect=401)
    p.api.post("/api/v1/auth/login", {"username": "bob", "password": "bob pass 1234"}, expect=401)
    assert bob.login("bob", password)["user"]["must_change_password"]
    assert _actions(p, bob_id)[-3:] == ["user.update", "user.update", "user.reset_password"]


def test_deleting_a_user_drops_sessions_and_memberships(platform: Platform) -> None:
    """Design §4.3 (D3): sessions and memberships go; the username can be reused."""
    p = platform
    carol = _member(p, "carol", "alpha", "maintainer")
    carol_id = carol.get("/api/v1/me")["user"]["id"]
    p.api.call("DELETE", f"{ADMIN}/users/{carol_id}", expect=204)
    carol.get("/api/v1/me", expect=401)
    assert "carol" not in [u["username"] for u in p.api.get(f"{ADMIN}/users")["items"]]
    assert [m["username"] for m in p.api.get(f"{ALPHA}/members")["items"]] == ["admin"]
    with p.app.state.sessionmaker() as db:
        assert db.scalars(select(TeamMember).where(TeamMember.user_id == carol_id)).all() == []
    p.api.call("DELETE", f"{ADMIN}/users/{carol_id}", expect=404)
    p.api.post(f"{ADMIN}/users", {"username": "carol"}, expect=201)
    assert _actions(p, carol_id)[-1] == "user.delete"


def test_the_last_active_admin_stays(platform: Platform) -> None:
    """Design §4.3 (D3): no self-deletion, and the last active admin cannot go."""
    p = platform
    me = p.api.get("/api/v1/me")["user"]["id"]
    p.api.call("DELETE", f"{ADMIN}/users/{me}", expect=422)
    p.api.call("PATCH", f"{ADMIN}/users/{me}", 422, json={"is_platform_admin": False})
    p.api.call("PATCH", f"{ADMIN}/users/{me}", 422, json={"status": "disabled"})

    root = p.api.post(f"{ADMIN}/users", {"username": "root", "is_platform_admin": True}, 201)
    p.api.call("PATCH", f"{ADMIN}/users/{me}", 200, json={"is_platform_admin": False})
    # Now root is the only one left; admin is no longer an admin and is refused.
    p.api.call("DELETE", f"{ADMIN}/users/{root['user']['id']}", expect=403)


def test_two_admins_disabling_each_other_keep_one(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = platform
    p.api.post(f"{ADMIN}/users", {"username": "root", "is_platform_admin": True}, expect=201)
    count = platform_service._other_active_admins

    def slow(*args: Any) -> int:
        result = count(*args)
        time.sleep(0.3)  # widen the window between the check and the write
        return result

    monkeypatch.setattr(platform_service, "_other_active_admins", slow)
    barrier = threading.Barrier(2)
    outcomes: list[Any] = [None, None]

    def disable(i: int, username: str) -> None:
        with p.app.state.sessionmaker() as db:
            user = db.scalars(select(User).where(User.username == username)).one()
            barrier.wait(timeout=10)
            try:
                platform_service.keep_an_admin(db, user, admin=True, active=False)
                user.status = "disabled"
                db.commit()
                outcomes[i] = "ok"
            except ApiError as exc:
                db.rollback()
                outcomes[i] = exc.status

    threads = [
        threading.Thread(target=disable, args=(i, name)) for i, name in enumerate(("admin", "root"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(outcomes, key=str) == [422, "ok"]


# ---- teams ---------------------------------------------------------------------------


def test_deleting_a_team_disables_jobs_and_cancels_queued_runs(
    platform: Platform, master_key_env: str
) -> None:
    """Design §4.3 (D3); REQ-AUD-06: the team disappears and its slug can be reused."""
    p = platform
    _, server = _zone_and_server(p)
    cred = _credential(p.api, ALPHA, server)
    job = _job(p.api, ALPHA, server, cred)
    run = p.api.post(f"{ALPHA}/jobs/{job}/sync", {}, expect=202)["run_id"]
    team_id = p.api.get(f"{ADMIN}/runs")["items"][0]["team_id"]

    p.api.call("PATCH", f"{ADMIN}/teams/alpha", 200, json={"name": "Alpha Team"})
    p.api.call("DELETE", f"{ADMIN}/teams/alpha", expect=204)

    p.api.get(f"{ALPHA}/jobs", expect=404)
    assert p.api.get("/api/v1/me")["teams"] == []
    assert p.api.get(f"{ADMIN}/teams")["items"] == []
    [row] = p.api.get(f"{ADMIN}/runs")["items"]
    assert (row["id"], row["status"], row["team_deleted"]) == (run, "canceled", True)
    assert row["error_message"] == "team deleted"
    with p.app.state.sessionmaker() as db:
        assert db.get(SyncJob, job).enabled is False
    assert _actions(p, team_id)[-2:] == ["team.update", "team.delete"]

    p.api.post(f"{ADMIN}/teams", {"slug": "alpha", "name": "New"}, expect=201)
    p.api.get(f"{ADMIN}/teams/alpha/members", expect=200)
    # The deleted team's credential no longer holds its Git server.
    p.api.call("DELETE", f"{ADMIN}/git-servers/{server}", expect=204)


# ---- zones and Git servers -------------------------------------------------------------


def test_zones_in_use_cannot_be_deleted(platform: Platform) -> None:
    p = platform
    zone, server = _zone_and_server(p)
    other = p.api.post(f"{ADMIN}/zones", {"name": "other"}, expect=201)["id"]
    worker = p.api.post(f"{ADMIN}/workers", {"name": "w", "zone_ids": [other]}, expect=201)

    r = p.api.call("DELETE", f"{ADMIN}/zones/{zone}", expect=422)
    assert "Git servers" in r["message"]
    r = p.api.call("DELETE", f"{ADMIN}/zones/{other}", expect=422)
    assert "workers" in r["message"]

    p.api.call("PATCH", f"{ADMIN}/zones/{other}", 409, json={"name": "z"})
    out = p.api.call("PATCH", f"{ADMIN}/zones/{other}", 200, json={"description": "dmz"})
    assert out["description"] == "dmz"
    p.api.call("PATCH", f"{ADMIN}/workers/{worker['worker']['id']}", 200, json={"zone_ids": []})
    p.api.call("DELETE", f"{ADMIN}/zones/{other}", expect=204)
    p.api.call("DELETE", f"{ADMIN}/zones/{other}", expect=404)
    p.api.call("DELETE", f"{ADMIN}/git-servers/{server}", expect=204)
    p.api.call("DELETE", f"{ADMIN}/zones/{zone}", expect=204)
    p.api.post(f"{ADMIN}/zones", {"name": "z"}, expect=201)  # the name is free again
    r = p.api.post(
        f"{ADMIN}/workers", {"name": "w2", "zone_ids": [zone]}, expect=404
    )  # a deleted zone cannot be used
    assert r["error_code"] == "NOT_FOUND"


def test_git_server_edits_and_deletion_rules(platform: Platform, master_key_env: str) -> None:
    p = platform
    zone, server = _zone_and_server(p)
    base = f"{ADMIN}/git-servers/{server}"
    out = p.api.call("PATCH", base, 200, json={"http_url": "https://git.example", "name": "g"})
    assert (out["http_url"], out["name"]) == ("https://git.example", "g")
    for body in (
        {"http_url": "https://u:p@git.example"},
        {"http_url": "ftp://git.example"},
        {"http_url": None},  # neither URL left
        {"name": None},
    ):
        p.api.call("PATCH", base, 422, json=body)
    p.api.call("PATCH", base, 404, json={"zone_id": "missing"})
    ssh_only = {
        "ssh_url": "ssh://git@git.example",
        # Host keys come with an SSH URL (ADR-0022).
        "ssh_known_hosts": "ssh-ed25519 "
        "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
        "http_url": None,
    }
    p.api.call("PATCH", base, 200, json=ssh_only)
    p.api.call("PATCH", base, 200, json={"http_url": "http://git.invalid"})  # M1 jobs need HTTP

    cred = _credential(p.api, ALPHA, server)
    r = p.api.call("DELETE", base, expect=422)
    assert "credentials" in r["message"]
    job = _job(p.api, ALPHA, server, cred)
    p.api.call("DELETE", f"{ALPHA}/jobs/{job}", expect=204)
    p.api.call("DELETE", f"{ALPHA}/credentials/{cred}", expect=204)
    p.api.call("DELETE", base, expect=204)
    assert p.api.get(f"{ADMIN}/git-servers")["items"] == []
    r = p.api.post(
        f"{ALPHA}/credentials",
        {"name": "late", "git_server_id": server, "kind": "token", "username": "u", "secret": "s"},
        expect=422,
    )
    assert _actions(p, server)[-3:] == [
        "git_server.update",
        "git_server.update",
        "git_server.delete",
    ]
    assert zone


# ---- workers ---------------------------------------------------------------------------


def _worker_call(p: Platform, token: str, expect: int) -> Any:
    r = TestClient(p.app).post(
        "/worker/v1/heartbeat",
        json={"version": "test"},
        headers={"Authorization": f"Bearer {token}", PROTOCOL_HEADER: str(PROTOCOL_VERSION)},
    )
    assert r.status_code == expect, r.text
    return r.json()


def test_worker_edits_token_rotation_and_deletion(platform: Platform) -> None:
    """Design §10.1, §4.3 (D3)."""
    p = platform
    zone = p.api.post(f"{ADMIN}/zones", {"name": "z"}, expect=201)["id"]
    created = p.api.post(f"{ADMIN}/workers", {"name": "w"}, expect=201)
    worker, token = created["worker"]["id"], created["token"]
    base = f"{ADMIN}/workers/{worker}"

    out = p.api.call(
        "PATCH", base, 200, json={"name": "w1", "zone_ids": [zone], "max_concurrency": 2}
    )
    assert (out["name"], out["zones"], out["max_concurrency"]) == ("w1", [zone], 2)
    p.api.call("PATCH", base, 422, json={"zone_ids": None})
    p.api.call("PATCH", base, 404, json={"zone_ids": ["missing"]})

    assert _worker_call(p, token, 200) == {"status": "active"}
    p.api.call("PATCH", base, 200, json={"status": "paused"})
    assert _worker_call(p, token, 200) == {"status": "paused"}
    p.api.call("PATCH", base, 200, json={"status": "disabled"})
    assert _worker_call(p, token, 403)["error_code"] == "WORKER_DISABLED"
    p.api.call("PATCH", base, 200, json={"status": "active"})

    new_token = p.api.post(f"{base}/token", expect=200)["token"]
    _worker_call(p, token, 401)
    _worker_call(p, new_token, 200)

    p.api.call("DELETE", base, expect=204)
    _worker_call(p, new_token, 401)
    assert [w["name"] for w in p.api.get(f"{ADMIN}/workers")["items"]] == ["builtin"]
    p.api.post(f"{ADMIN}/workers", {"name": "w1"}, expect=201)  # the name is free again
    assert _actions(p, worker)[-2:] == ["worker.rotate_token", "worker.delete"]


def test_the_builtin_worker_keeps_its_identity(platform: Platform) -> None:
    """Design §10.1: it can be paused or disabled, but not renamed, rezoned, deleted or
    given a token."""
    p = platform
    builtin = next(w for w in p.api.get(f"{ADMIN}/workers")["items"] if w["builtin"])
    base = f"{ADMIN}/workers/{builtin['id']}"
    p.api.call("PATCH", base, 422, json={"name": "other"})
    zone = p.api.post(f"{ADMIN}/zones", {"name": "z"}, expect=201)["id"]
    p.api.call("PATCH", base, 422, json={"zone_ids": [zone]})
    p.api.post(f"{base}/token", expect=422)
    p.api.call("DELETE", base, expect=422)
    out = p.api.call("PATCH", base, 200, json={"status": "paused", "max_concurrency": 1})
    assert (out["status"], out["max_concurrency"]) == ("paused", 1)


def test_a_deleted_team_runs_nothing_and_takes_no_job_saves(
    platform: Platform, master_key_env: str
) -> None:
    """Design §4.3: requests that got past the team check before the deletion committed
    cannot bring the team's work back."""
    p = platform
    _, server = _zone_and_server(p)
    cred = _credential(p.api, ALPHA, server)
    job = _job(p.api, ALPHA, server, cred)
    with p.app.state.sessionmaker() as db:
        team = db.scalars(select(Team).where(Team.slug == "alpha")).one()
        ctx = TeamContext(
            db=db, team=team, user=db.get(User, team_owner_id(db, team)), role=Role.OWNER
        )
        platform_service.delete_team(db, team, actor_user_id=ctx.user.id)
        db.commit()
        # A run queued by a trigger that read the job before it was disabled.
        row = db.get(SyncJob, job)
        assert row is not None
        row.enabled = True
        db.add(Run(job_id=job, team_id=team.id))
        db.commit()
        assert p.agent.client.claim(1) == []
        # A job save that loaded the team before the deletion.
        body = JobIn.model_validate(
            {
                "name": "late",
                "rules": [{"source_pattern": "refs/heads/*"}],
                "remotes": [
                    {
                        "name": n,
                        "role": role,
                        "git_server_id": server,
                        "repo_path": f"late-{n}.git",
                        "credential_id": cred,
                    }
                    for n, role in (("s", "source"), ("d", "target"))
                ],
            }
        )
        with pytest.raises(ApiError) as caught:
            job_service.save_job(ctx, None, body)
        assert caught.value.status == 404
        db.rollback()


def team_owner_id(db: Any, team: Team) -> str:
    return str(
        db.scalar(
            select(TeamMember.user_id).where(
                TeamMember.team_id == team.id, TeamMember.role == "owner"
            )
        )
    )


def test_concurrent_deletes_report_the_second_as_gone(platform: Platform) -> None:
    p = platform
    bob = p.api.post(f"{ADMIN}/users", {"username": "bob"}, expect=201)["user"]["id"]
    me = p.api.get("/api/v1/me")["user"]["id"]
    with p.app.state.sessionmaker() as first, p.app.state.sessionmaker() as second:
        a, b = first.get(User, bob), second.get(User, bob)
        assert a is not None and b is not None
        platform_service.delete_user(first, a, actor_user_id=me)
        first.commit()
        with pytest.raises(ApiError) as caught:
            platform_service.delete_user(second, b, actor_user_id=me)
        assert caught.value.status == 404
    assert _actions(p, bob).count("user.delete") == 1


def test_builtin_worker_accepts_its_unchanged_identity(platform: Platform) -> None:
    p = platform
    builtin = next(w for w in p.api.get(f"{ADMIN}/workers")["items"] if w["builtin"])
    body = {"name": builtin["name"], "zone_ids": [], "max_concurrency": 3}
    out = p.api.call("PATCH", f"{ADMIN}/workers/{builtin['id']}", 200, json=body)
    assert out["max_concurrency"] == 3


def test_req_aud_04_git_server_audit_shows_trust_changes_and_skips_no_ops(
    platform: Platform,
) -> None:
    """A replaced CA bundle changes whom workers trust: the audit must show that it
    changed (by digest, not in full), and a save that changes nothing leaves no record."""
    p = platform
    _, server = _zone_and_server(p)
    base = f"{ADMIN}/git-servers/{server}"
    p.api.call("PATCH", base, 200, json={"http_url": "https://git.example"})
    recorded = len(_actions(p, server))
    p.api.call("PATCH", base, 200, json={"name": "git"})  # as it already is
    assert len(_actions(p, server)) == recorded

    def trust() -> list[tuple[str | None, str | None]]:
        with p.app.state.sessionmaker() as db:
            rows = db.scalars(
                select(AuditLog)
                .where(AuditLog.object_id == server, AuditLog.action == "git_server.update")
                .order_by(AuditLog.created_at, AuditLog.id)
            ).all()
            return [
                ((r.before or {}).get("ca_bundle_sha256"), (r.after or {}).get("ca_bundle_sha256"))
                for r in rows
            ]

    p.api.call("PATCH", base, 200, json={"ca_bundle": "first"})
    p.api.call("PATCH", base, 200, json={"ca_bundle": "second"})
    p.api.call("PATCH", base, 200, json={"ca_bundle": None})
    (_, a), (b, c), (d, e) = trust()[-3:]
    assert a is not None and a == b and c is not None and c != a and c == d and e is None
    with p.app.state.sessionmaker() as db:
        logged = db.scalars(select(AuditLog).where(AuditLog.object_id == server)).all()
        assert not any("first" in str(r.before) + str(r.after) for r in logged)


def test_worker_online_state_is_decided_by_the_server(platform: Platform) -> None:
    """design §11.1, §15.1: active and seen within the last minute, by the Server's clock."""
    p = platform
    created = p.api.post(f"{ADMIN}/workers", {"name": "w"}, expect=201)
    worker, token = created["worker"]["id"], created["token"]
    assert created["worker"]["online"] is False  # never seen yet

    def online() -> bool:
        return next(
            bool(w["online"]) for w in p.api.get(f"{ADMIN}/workers")["items"] if w["id"] == worker
        )

    _worker_call(p, token, 200)
    assert online()
    out = p.api.call("PATCH", f"{ADMIN}/workers/{worker}", 200, json={"status": "paused"})
    assert out["online"] is False and not online()
    p.api.call("PATCH", f"{ADMIN}/workers/{worker}", 200, json={"status": "active"})
    with p.app.state.sessionmaker() as db:
        row = db.get(Worker, worker)
        assert row is not None
        row.last_seen_at = utcnow() - timedelta(seconds=61)
        db.commit()
    assert not online()
