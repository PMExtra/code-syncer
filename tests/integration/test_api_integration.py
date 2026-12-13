"""API integration as a per-credential switch (ADR-0020, REQ-SRV-02, REQ-SRV-05, §11.1)."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import update

from code_syncer.server.models import Credential
from tests.integration.conftest import GIT_USER, TOKEN, Platform
from tests.integration.git_server import GitHttpServer
from tests.integration.test_inspections import (
    GITLAB_TOKEN,
    Servers,
    cred_row,
    inspect,
    make_servers,
    run,
)

API_PATH = "/api/v4/personal_access_tokens/self"
LIST = {"username": GIT_USER, "repo_path": "src.git"}  # a connection test
OTHER = "tok-Other-9b8c7d6e5f"


@pytest.fixture
def servers(platform: Platform, git_server: GitHttpServer) -> Servers:
    return make_servers(platform, git_server)


def _api_calls(git: GitHttpServer) -> int:
    return sum(1 for path, _ in git.requests if path == API_PATH)


def _create(p: Platform, servers: Servers, expect: int, **extra: Any) -> Any:
    body = {
        "name": "c",
        "git_server_id": servers.id["gitlab"],
        "username": GIT_USER,
        "secret": TOKEN,
        **extra,
    }
    return p.api.post(p.t("/credentials"), body, expect=expect)


def _proof(p: Platform, servers: Servers, secret: str = TOKEN, **extra: Any) -> str:
    body = {"git_server_id": servers.id["gitlab"], "secret": secret, "api": True, **extra}
    task = inspect(p, body)
    run(p, task["id"])
    return str(task["id"])


def _patch(p: Platform, cred: str, body: dict[str, Any], expect: int = 200) -> Any:
    return p.api.call("PATCH", p.t(f"/credentials/{cred}"), expect, json=body)


def test_platform_api_is_used_only_when_asked_adr_0020(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    listed = {s["name"]: s["api_capable"] for s in p.api.get(p.t("/git-servers"))["items"]}
    assert listed == {"gitlab": True, "generic": False}

    gitlab = servers.id["gitlab"]
    # A GitLab token without API integration is checked like any git credential.
    inspect(p, {"git_server_id": gitlab, "secret": TOKEN}, expect=422)
    done = run(p, inspect(p, {"git_server_id": gitlab, "secret": TOKEN, **LIST})["id"])
    assert (done["status"], done["connected"], done["token"]) == ("succeeded", True, None)
    assert _api_calls(git_server) == 0

    # Saved without any inspection, and tested the same way; its expiry is the user's.
    cred = _create(p, servers, 201, expires_at="2030-01-01T00:00:00Z", expiry_reminder_enabled=True)
    assert cred["api_enabled"] is False
    run(p, inspect(p, {"credential_id": cred["id"], "repo_path": "src.git"})["id"])
    assert _api_calls(git_server) == 0
    row = cred_row(p, cred["id"])
    assert row.status == "valid" and row.expires_at is not None and row.expires_at.year == 2030

    # Asking for the API where there is none is refused.
    generic = servers.id["generic"]
    inspect(p, {"git_server_id": generic, "secret": TOKEN, "api": True}, expect=422)
    basic = {"git_server_id": gitlab, "secret": TOKEN, "kind": "basic", "api": True}
    inspect(p, {**basic, "repo_path": "src.git"}, expect=422)


def test_turning_it_on_needs_a_matching_inspection_with_api_scope_adr_0020(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    _create(p, servers, 422, api_enabled=True)  # no inspection
    _create(p, servers, 422, api_enabled=True, inspection_id="nope")
    # An inspection of another token, or with a repository listing only.
    git_server.api_tokens[OTHER] = GITLAB_TOKEN
    _create(p, servers, 422, api_enabled=True, inspection_id=_proof(p, servers, OTHER))
    listing = run(
        p,
        inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, **LIST})["id"],
    )
    _create(p, servers, 422, api_enabled=True, inspection_id=listing["id"])
    # A token without the full API scope.
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "scopes": ["read_api", "self_rotate"]}
    out = _create(p, servers, 422, api_enabled=True, inspection_id=_proof(p, servers))
    assert "api scope" in out["message"]
    # A failed inspection.
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "active": False}
    _create(p, servers, 422, api_enabled=True, inspection_id=_proof(p, servers))

    git_server.api_tokens[TOKEN] = GITLAB_TOKEN
    proof = _proof(p, servers)
    # On a generic server, or with an expiry of the user's: refused.
    _create(
        p, servers, 422, api_enabled=True, inspection_id=proof, git_server_id=servers.id["generic"]
    )
    _create(
        p, servers, 422, api_enabled=True, inspection_id=proof, expires_at="2030-01-01T00:00:00Z"
    )
    cred = _create(p, servers, 201, api_enabled=True, inspection_id=proof)
    assert cred["api_enabled"] is True and cred["status"] == "valid"
    assert cred["expires_at"].startswith("2027-03-01T00:00")
    assert cred["last_checked_at"] is not None
    assert TOKEN not in "".join(p.api.seen)


def test_switching_a_saved_credential_adr_0020(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    cred = _create(
        p, servers, 201, expires_at="2030-01-01T00:00:00Z", expiry_reminder_enabled=True
    )["id"]
    _patch(p, cred, {"api_enabled": True}, expect=422)

    # The saved token is inspected through the API before the switch; that alone
    # leaves the user's expiry alone.
    proof = inspect(p, {"credential_id": cred, "api": True})
    assert run(p, proof["id"])["credential_updated"] is True
    assert cred_row(p, cred).expires_at.year == 2030  # type: ignore[union-attr]
    out = _patch(p, cred, {"api_enabled": True, "inspection_id": proof["id"]})
    assert out["api_enabled"] is True and out["expires_at"].startswith("2027-03-01")
    _patch(p, cred, {"expires_at": "2031-01-01T00:00:00Z"}, expect=422)

    # A new token while on needs its own inspection.
    git_server.api_tokens[OTHER] = {**GITLAB_TOKEN, "expires_at": "2027-06-01"}
    _patch(p, cred, {"secret": OTHER}, expect=422)
    _patch(p, cred, {"secret": OTHER, "inspection_id": proof["id"]}, expect=422)
    out = _patch(p, cred, {"secret": OTHER, "inspection_id": _proof(p, servers, OTHER)})
    assert out["expires_at"].startswith("2027-06-01") and out["status"] == "valid"
    assert cred_row(p, cred).secret_version == 2

    # An inspection from before the token changed proves nothing about the new one.
    _patch(p, cred, {"api_enabled": False})
    stale = inspect(p, {"credential_id": cred, "api": True})
    run(p, stale["id"])
    _patch(p, cred, {"secret": TOKEN})
    _patch(p, cred, {"api_enabled": True, "inspection_id": stale["id"]}, expect=422)

    # Turning it off needs nothing; the expiry stays for the user to keep up.
    row = cred_row(p, cred)
    assert row.api_enabled is False and row.expires_at is not None
    assert row.expiry_reminder_enabled is True  # followed the switch (design §11.2)
    out = _patch(p, cred, {"expiry_reminder_enabled": False})  # forgets the date
    assert out["expires_at"] is None and out["expiry_reminder_enabled"] is False
    audit = p.api.get(p.t("/audit-logs"))["items"]
    assert any(
        a["action"] == "credential.update"
        and a["after"]["api_enabled"] is False
        and a["before"]["api_enabled"] is True
        for a in audit
    )


def test_a_test_connection_reports_a_lost_api_scope_adr_0020(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    cred = _create(p, servers, 201, api_enabled=True, inspection_id=_proof(p, servers))["id"]
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "scopes": ["read_repository"]}
    done = run(p, inspect(p, {"credential_id": cred})["id"])  # through the API: it is on
    assert done["status"] == "succeeded" and done["credential_updated"] is True
    row = cred_row(p, cred)
    assert row.status == "valid" and row.api_enabled is True  # not switched off for the user
    assert "api scope" in (row.last_error or "")


def test_a_proof_from_another_team_does_not_count_adr_0020(
    platform: Platform, servers: Servers
) -> None:
    p = platform
    p.api.post("/api/v1/admin/teams", {"slug": "beta", "name": "Beta"}, expect=201)
    me = p.api.get("/api/v1/me")["user"]["username"]
    p.api.put("/api/v1/admin/teams/beta/members", {"username": me, "role": "owner"})
    p.team = "beta"
    proof = _proof(p, servers)
    p.team = "alpha"
    out = _create(p, servers, 422, api_enabled=True, inspection_id=proof)
    assert "recent inspection" in out["message"]  # as if it did not exist


def test_a_server_without_an_api_turns_the_switch_off_adr_0020(
    platform: Platform, servers: Servers
) -> None:
    p = platform
    cred = _create(p, servers, 201, api_enabled=True, inspection_id=_proof(p, servers))["id"]
    p.api.call(
        "PATCH",
        f"/api/v1/admin/git-servers/{servers.id['gitlab']}",
        200,
        json={"provider": "generic"},
    )
    assert cred_row(p, cred).api_enabled is False
    entry = p.api.get("/api/v1/admin/audit-logs", params={"object_id": servers.id["gitlab"]})
    assert entry["items"][0]["after"]["credentials_api_disabled"] == [cred]
    # It is tested like any git credential now.
    done = run(p, inspect(p, {"credential_id": cred, **LIST})["id"])
    assert done["status"] == "succeeded" and done["token"] is None


def test_a_new_username_with_the_switch_stays_untested_adr_0020(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    cred = _create(p, servers, 201)["id"]
    proof = inspect(p, {"credential_id": cred, "api": True})
    run(p, proof["id"])
    out = _patch(p, cred, {"api_enabled": True, "inspection_id": proof["id"], "username": "x"})
    assert out["api_enabled"] is True and out["expires_at"].startswith("2027-03-01")
    assert out["status"] == "unknown"  # git has not tried the new username yet

    # Likewise with a new token too: its proof used the API, not git.
    _patch(p, cred, {"api_enabled": False})
    git_server.api_tokens[OTHER] = GITLAB_TOKEN
    proof_id = _proof(p, servers, OTHER)
    out = _patch(
        p, cred, {"secret": OTHER, "username": "y", "api_enabled": True, "inspection_id": proof_id}
    )
    assert out["api_enabled"] is True and out["status"] == "unknown"


def test_a_stale_switch_is_cleared_on_save_adr_0020(platform: Platform, servers: Servers) -> None:
    """Should a credential ever keep the switch where the server has no API."""
    p = platform
    generic = servers.id["generic"]
    cred = _create(p, servers, 201, git_server_id=generic)["id"]
    with p.app.state.sessionmaker() as db:
        db.execute(update(Credential).where(Credential.id == cred).values(api_enabled=True))
        db.commit()
    out = _patch(p, cred, {"expires_at": "2030-01-01T00:00:00Z", "expiry_reminder_enabled": True})
    assert out["api_enabled"] is False and out["expires_at"].startswith("2030-01-01")
    audit = p.api.get(p.t("/audit-logs"))["items"][0]
    assert (audit["before"]["api_enabled"], audit["after"]["api_enabled"]) == (True, False)
