"""Reading the operation audit (REQ-AUD-04, design §12, §14.5)."""

from __future__ import annotations

import base64
from datetime import timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import select

from code_syncer.server.models import AuditLog, utcnow
from tests.integration.conftest import Platform
from tests.integration.test_team_authz import _member

ADMIN = "/api/v1/admin"
ALPHA = "/api/v1/teams/alpha"


def _logs(api: Any, path: str, **params: str) -> list[dict[str, Any]]:
    query = "&".join(f"{k}={quote(v)}" for k, v in params.items())
    items: list[dict[str, Any]] = api.get(f"{path}?{query}")["items"]
    return items


def test_failed_logins_are_audited_only_for_existing_accounts(platform: Platform) -> None:
    """D4: wrong password and disabled account are recorded; unknown names are not."""
    p = platform
    bob = _member(p, "bob", "alpha", "viewer")
    bob_id = bob.get("/api/v1/me")["user"]["id"]
    p.api.post("/api/v1/auth/login", {"username": "bob", "password": "wrong"}, expect=401)
    p.api.call("PATCH", f"{ADMIN}/users/{bob_id}", 200, json={"status": "disabled"})
    p.api.post("/api/v1/auth/login", {"username": "bob", "password": "bob pass 1234"}, expect=401)
    p.api.post("/api/v1/auth/login", {"username": "ghost", "password": "x"}, expect=401)

    failed = _logs(p.api, f"{ADMIN}/audit-logs", action="user.login_failed")
    assert [(f["object_id"], f["after"]["reason"], f["actor"]) for f in failed] == [
        (bob_id, "disabled", None),
        (bob_id, "bad_password", None),
    ]
    with p.app.state.sessionmaker() as db:
        rows = db.scalars(select(AuditLog).where(AuditLog.action == "user.login_failed")).all()
    assert [r.object_id for r in rows] == [bob_id, bob_id]  # nothing for "ghost"


def test_naive_times_are_refused(platform: Platform) -> None:
    """Times without a zone are ambiguous: 422, not a server error."""
    p = platform
    for path in (f"{ALPHA}/audit-logs", f"{ADMIN}/audit-logs"):
        p.api.get(f"{path}?since=2026-12-06T10:00:00", expect=422)
        p.api.get(f"{path}?until=2026-12-06T10:00:00", expect=422)
        p.api.get(f"{path}?since=2026-12-06T10:00:00%2B08:00", expect=200)
    naive = base64.urlsafe_b64encode(b"2026-12-06T10:00:00|x").decode()
    p.api.get(f"{ALPHA}/audit-logs?cursor={naive}", expect=422)
    p.api.get(f"{ALPHA}/runs?cursor={naive}", expect=422)


def test_team_audit_shows_only_the_team(platform: Platform) -> None:
    """REQ-AUD-04: operators read their team's audit; other teams and platform records
    stay out; filters and paging work; deleted actors keep their names."""
    p = platform
    p.api.post(f"{ADMIN}/teams", {"slug": "beta", "name": "Beta"}, expect=201)
    p.api.put(f"{ADMIN}/teams/beta/members", {"username": "admin", "role": "owner"})
    op = _member(p, "olga", "alpha", "operator")
    carol = _member(p, "carol", "alpha", "viewer")
    carol_id = carol.get("/api/v1/me")["user"]["id"]
    p.api.put(f"{ALPHA}/members", {"username": "carol", "role": "operator"})
    p.api.put(f"{ALPHA}/members", {"username": "carol", "role": "viewer"})
    p.api.put("/api/v1/teams/beta/members", {"username": "carol", "role": "viewer"})

    logs = _logs(op, f"{ALPHA}/audit-logs")
    team_ids = {log["team_id"] for log in logs}
    alpha = next(t for t in p.api.get(f"{ADMIN}/teams")["items"] if t["slug"] == "alpha")
    assert team_ids == {alpha["id"]}
    assert "user.login" not in {log["action"] for log in logs}  # platform records

    mine = _logs(op, f"{ALPHA}/audit-logs", object_id=carol_id, action="team.member.set")
    assert [(m["before"] or {}).get("role") for m in mine] == ["operator", "viewer", None]
    assert {m["actor"] for m in mine} == {"admin"}

    first = op.get(f"{ALPHA}/audit-logs?object_id={carol_id}&limit=2")
    assert len(first["items"]) == 2 and first["next_cursor"]
    rest = op.get(f"{ALPHA}/audit-logs?object_id={carol_id}&limit=2&cursor={first['next_cursor']}")
    assert [r["id"] for r in first["items"] + rest["items"]] == [m["id"] for m in mine]
    assert rest["next_cursor"] is None

    later = quote((utcnow() + timedelta(minutes=1)).isoformat())
    assert op.get(f"{ALPHA}/audit-logs?since={later}")["items"] == []
    assert len(op.get(f"{ALPHA}/audit-logs?until={later}&object_id={carol_id}")["items"]) == 3
    op.get(f"{ALPHA}/audit-logs?cursor=junk", expect=422)

    # The actor's name survives the actor's deletion (REQ-AUD-06).
    me = p.api.get("/api/v1/me")["user"]["id"]
    root = p.api.post(f"{ADMIN}/users", {"username": "root", "is_platform_admin": True}, 201)
    root_api = p.new_api()
    root_api.login("root", root["initial_password"])
    root_api.post(
        "/api/v1/auth/password",
        {"old_password": root["initial_password"], "new_password": "root pass 1234"},
        expect=204,
    )
    root_api.call("DELETE", f"{ADMIN}/users/{me}", expect=204)
    actors = {
        m["actor"]
        for m in _logs(
            root_api, f"{ADMIN}/audit-logs", object_id=carol_id, action="team.member.set"
        )
    }
    assert actors == {"admin"}


def test_admin_audit_filters_by_team_or_platform(platform: Platform) -> None:
    p = platform
    alpha = next(t for t in p.api.get(f"{ADMIN}/teams")["items"] if t["slug"] == "alpha")
    p.api.post(f"{ADMIN}/zones", {"name": "z"}, expect=201)

    everything = _logs(p.api, f"{ADMIN}/audit-logs")
    assert {"zone.create", "team.create", "user.login"} <= {e["action"] for e in everything}
    platform_only = _logs(p.api, f"{ADMIN}/audit-logs", platform_only="true")
    assert all(e["team_id"] is None for e in platform_only)
    assert "zone.create" in {e["action"] for e in platform_only}
    team = _logs(p.api, f"{ADMIN}/audit-logs", team_id=alpha["id"])
    assert team and all(e["team_id"] == alpha["id"] for e in team)
    assert len(everything) == len(platform_only) + len(team)
    p.api.get(f"{ADMIN}/audit-logs?team_id={alpha['id']}&platform_only=true", expect=422)
    zones = _logs(p.api, f"{ADMIN}/audit-logs", object_type="zone")
    assert [z["action"] for z in zones] == ["zone.create"]


def test_naive_credential_expiry_is_refused(platform: Platform, master_key_env: str) -> None:
    p = platform
    zone = p.api.post(f"{ADMIN}/zones", {"name": "z"}, expect=201)["id"]
    server = p.api.post(
        f"{ADMIN}/git-servers",
        {
            "name": "g",
            "provider": "generic",
            "http_url": "http://g.invalid",
            "zone_id": zone,
            "default_access": "write",
        },
        expect=201,
    )["id"]
    body = {"name": "c", "git_server_id": server, "kind": "token", "username": "u", "secret": "s"}
    p.api.post(
        f"{ALPHA}/credentials",
        {**body, "expires_at": "2027-01-01T00:00:00", "expiry_reminder_enabled": True},
        expect=422,
    )
    cred = p.api.post(
        f"{ALPHA}/credentials",
        {**body, "expires_at": "2027-01-01T00:00:00Z", "expiry_reminder_enabled": True},
        expect=201,
    )
    p.api.call(
        "PATCH", f"{ALPHA}/credentials/{cred['id']}", 422, json={"expires_at": "2027-02-01T00:00"}
    )
