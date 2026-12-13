"""Credential inspections and connection tests (REQ-SRV-03, REQ-SRV-05, design §11.1).

GitLab's token API is a stub on the test git server, shaped after GitLab's
documentation; it has not been checked against a real GitLab (design §11.1).
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import select

from code_syncer.core.protocol import CredentialTaskReport
from code_syncer.server.models import Credential, Worker
from code_syncer.server.services import inspections as inspection_service
from code_syncer.worker.client import LeaseLost
from tests.integration.conftest import GIT_USER, TOKEN, Platform
from tests.integration.git_server import GitHttpServer

GITLAB_TOKEN = {
    "id": 42,
    "name": "syncer",
    "revoked": False,
    "active": True,
    "scopes": ["api", "read_repository"],
    "user_id": 7,
    "created_at": "2026-11-01T08:00:00.000Z",
    "last_used_at": None,
    "expires_at": "2027-03-01",
}


class Servers:
    def __init__(self, p: Platform, git: GitHttpServer) -> None:
        self.p = p
        zone = p.api.post("/api/v1/admin/zones", {"name": "z"}, expect=201)
        self.id: dict[str, str] = {}
        for provider in ("gitlab", "generic"):
            server = p.api.post(
                "/api/v1/admin/git-servers",
                {
                    "name": provider,
                    "provider": provider,
                    "http_url": git.url,
                    "zone_id": zone["id"],
                    "ca_bundle": git.ca_pem,
                    "default_access": "write",
                },
                expect=201,
            )
            self.id[provider] = server["id"]

    def credential(self, provider: str, secret: str = TOKEN, kind: str = "token") -> str:
        out = self.p.api.post(
            self.p.t("/credentials"),
            {
                "name": f"{provider}-{kind}-{secret[:4]}",
                "git_server_id": self.id[provider],
                "kind": kind,
                "username": GIT_USER,
                "secret": secret,
            },
            expect=201,
        )
        return str(out["id"])

    def api_credential(self, secret: str = TOKEN) -> str:
        """A GitLab token with API integration, proven by an inspection (ADR-0020)."""
        task = inspect(self.p, {"git_server_id": self.id["gitlab"], "secret": secret, "api": True})
        assert run(self.p, task["id"])["status"] == "succeeded"
        out = self.p.api.post(
            self.p.t("/credentials"),
            {
                "name": f"gitlab-api-{secret[:4]}",
                "git_server_id": self.id["gitlab"],
                "username": GIT_USER,
                "secret": secret,
                "api_enabled": True,
                "inspection_id": task["id"],
            },
            expect=201,
        )
        return str(out["id"])


def make_servers(platform: Platform, git_server: GitHttpServer) -> Servers:
    git_server.create_repo("src")
    git_server.api_tokens[TOKEN] = GITLAB_TOKEN
    platform.agent.client.heartbeat(0)  # the builtin worker is online
    return Servers(platform, git_server)


@pytest.fixture
def servers(platform: Platform, git_server: GitHttpServer) -> Servers:
    return make_servers(platform, git_server)


def inspect(p: Platform, body: dict[str, Any], expect: int = 202) -> Any:
    return p.api.post(p.t("/credential-inspections"), body, expect=expect)


def result(p: Platform, task_id: str) -> dict[str, Any]:
    out: dict[str, Any] = p.api.get(p.t(f"/credential-inspections/{task_id}"))
    return out


def run(p: Platform, task_id: str) -> dict[str, Any]:
    assert p.agent.credential_task_once() == 1
    return result(p, task_id)


def cred_row(p: Platform, cred_id: str) -> Credential:
    with p.app.state.sessionmaker() as db:
        cred: Credential | None = db.get(Credential, cred_id)
        assert cred is not None
        db.expunge(cred)
        return cred


def test_req_srv_05_unsaved_gitlab_token_is_inspected_on_a_worker(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    task = inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True})
    assert task["status"] == "pending" and task["token"] is None
    assert result(p, task["id"])["status"] == "pending"

    done = run(p, task["id"])
    assert done["status"] == "succeeded", done
    assert done["token"] == {
        "name": "syncer",
        "active": True,
        "expires_at": "2027-03-01",
        "scopes": ["api", "read_repository"],
        "can_rotate": True,
    }
    assert done["credential_updated"] is False  # nothing saved to update
    assert ("/api/v4/personal_access_tokens/self", None) in git_server.requests

    # No rotation scope.
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "scopes": ["read_repository"]}
    task = inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True})
    assert run(p, task["id"])["token"]["can_rotate"] is False

    # A self_rotate token without expiry.
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "scopes": ["self_rotate"], "expires_at": None}
    task = inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True})
    token = run(p, task["id"])["token"]
    assert token["can_rotate"] is True and token["expires_at"] is None
    assert TOKEN not in "".join(p.api.seen)


def test_req_srv_05_token_failures_are_classified(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    gitlab = servers.id["gitlab"]
    cases: list[tuple[str, int | None, dict[str, Any] | None, str]] = [
        ("wrong-token-value", None, None, "AUTH_FAILED"),
        (TOKEN, None, {**GITLAB_TOKEN, "active": False}, "AUTH_FAILED"),
        (TOKEN, None, {**GITLAB_TOKEN, "revoked": True}, "AUTH_FAILED"),
        (TOKEN, 403, None, "ACCESS_DENIED"),
        (TOKEN, 404, None, "UNKNOWN_ERROR"),  # not GitLab, or too old
        (TOKEN, 302, None, "UNKNOWN_ERROR"),  # not followed: the token stays here
        (TOKEN, 502, None, "UNKNOWN_ERROR"),
    ]
    messages = {}
    for secret, status, token, code in cases:
        git_server.api_status = status
        if token is not None:
            git_server.api_tokens[TOKEN] = token
        done = run(p, inspect(p, {"git_server_id": gitlab, "secret": secret, "api": True})["id"])
        assert (done["status"], done["error_code"]) == ("failed", code), (secret, status, token)
        assert secret not in done["error_message"]
        messages[status] = done["error_message"]
    assert "15.5" in messages[404] and "redirect" in messages[302] and "502" in messages[502]
    assert not any(path.startswith("/x") for path, _ in git_server.requests)


def test_req_srv_03_test_connection_of_a_saved_credential(
    platform: Platform, servers: Servers
) -> None:
    p = platform
    good = servers.credential("generic")
    bad = servers.credential("generic", secret="not-the-token")

    # Generic servers have no token API: a repository is needed.
    inspect(p, {"credential_id": good}, expect=422)

    done = run(p, inspect(p, {"credential_id": good, "repo_path": "src.git"})["id"])
    assert (done["status"], done["connected"], done["token"]) == ("succeeded", True, None)
    assert done["credential_updated"] is True
    row = cred_row(p, good)
    assert row.status == "valid" and row.last_checked_at is not None and row.last_error is None

    done = run(p, inspect(p, {"credential_id": bad, "repo_path": "src.git"})["id"])
    assert (done["status"], done["connected"], done["error_code"]) == (
        "failed",
        False,
        "AUTH_FAILED",
    )
    assert cred_row(p, bad).status == "invalid"

    # A missing repository says nothing about the credential.
    done = run(p, inspect(p, {"credential_id": good, "repo_path": "nope.git"})["id"])
    assert done["error_code"] == "REPO_NOT_FOUND"
    row = cred_row(p, good)
    assert row.status == "valid" and row.last_error

    listed = p.api.get(p.t(f"/credentials/{good}"))
    assert listed["status"] == "valid"


def test_req_srv_06_inspected_expiry_is_written_to_the_saved_token(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    p = platform
    cred = servers.api_credential()
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "expires_at": "2027-03-01"}
    done = run(p, inspect(p, {"credential_id": cred, "repo_path": "src.git"})["id"])
    assert done["status"] == "succeeded" and done["connected"] is True
    assert p.api.get(p.t(f"/credentials/{cred}"))["expires_at"].startswith("2027-03-01T00:00")
    assert cred_row(p, cred).status == "valid"

    # GitLab says 403: the token may be fine, its status stays.
    git_server.api_status = 403
    done = run(p, inspect(p, {"credential_id": cred, "api": True})["id"])
    assert done["error_code"] == "ACCESS_DENIED"
    row = cred_row(p, cred)
    assert row.status == "valid" and "403" in (row.last_error or "")


def test_req_srv_05_a_token_gitlab_will_not_describe_can_still_list(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    """A read_repository-only token gets 403 from the API but works for git."""
    p = platform
    cred = servers.credential("gitlab")
    git_server.api_status = 403
    done = run(p, inspect(p, {"credential_id": cred, "repo_path": "src.git", "api": True})["id"])
    assert (done["status"], done["error_code"], done["connected"]) == (
        "failed",
        "ACCESS_DENIED",
        True,
    )
    row = cred_row(p, cred)
    assert row.status == "valid" and "403" in (row.last_error or "")
    assert row.expires_at is None  # nothing was learned about the expiry

    # A rejected token is not listed at all.
    git_server.api_status = None
    git_server.api_tokens.clear()
    listed = len(git_server.requests)
    done = run(p, inspect(p, {"credential_id": cred, "repo_path": "src.git", "api": True})["id"])
    assert (done["error_code"], done["connected"]) == ("AUTH_FAILED", None)
    assert len(git_server.requests) == listed + 1  # the API call alone
    assert cred_row(p, cred).status == "invalid"


def test_req_srv_03_result_for_a_changed_credential_is_not_recorded(
    platform: Platform, servers: Servers, git_server: GitHttpServer
) -> None:
    """Like a stale AUTH_FAILED from a run (design §8.8)."""
    p = platform
    cred = servers.credential("gitlab")
    task = inspect(p, {"credential_id": cred, "api": True})
    git_server.api_tokens.clear()  # the old token stops working...
    p.api.call(
        "PATCH", p.t(f"/credentials/{cred}"), 200, json={"secret": "a-fresh-token-value"}
    )  # ...and is replaced before the check runs
    done = run(p, task["id"])
    assert done["error_code"] == "AUTH_FAILED" and done["credential_updated"] is False
    assert cred_row(p, cred).status == "unknown"


def test_req_srv_05_needs_an_online_worker_of_the_zone(
    platform: Platform, servers: Servers
) -> None:
    p = platform
    with p.app.state.sessionmaker() as db:
        for worker in db.scalars(select(Worker)):
            worker.last_seen_at = None
        db.commit()
    out = inspect(
        p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True}, expect=409
    )
    assert out["error_code"] == "NO_WORKER"
    assert inspection_service.store.tasks == {}


def test_req_srv_05_tasks_expire_and_late_reports_are_refused(
    platform: Platform, servers: Servers
) -> None:
    p = platform
    task = inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True})
    work = p.agent.client.claim_work(0, 0, 2).credential_tasks
    assert [w.task_id for w in work] == [task["id"]]
    assert result(p, task["id"])["status"] == "running"
    assert p.agent.client.claim_work(0, 0, 2).credential_tasks == []  # handed out once

    held = inspection_service.store.tasks[task["id"]]
    assert held.credential is None  # the plaintext left with the worker
    held.deadline = time.monotonic() - 1
    with pytest.raises(LeaseLost):
        p.agent.client.report_credential_task(
            task["id"], CredentialTaskReport(lease_token=work[0].lease_token)
        )
    assert result(p, task["id"])["status"] == "expired"

    # A forged lease is refused as well.
    other = inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True})
    p.agent.client.claim_work(0, 0, 2)
    with pytest.raises(LeaseLost):
        p.agent.client.report_credential_task(
            other["id"], CredentialTaskReport(lease_token="forged")
        )

    # Finished results are dropped after a while.
    inspection_service.store.tasks[other["id"]].deadline = time.monotonic() - 1
    held.finished = time.monotonic() - inspection_service.RESULT_SECONDS
    p.api.get(p.t(f"/credential-inspections/{task['id']}"), expect=404)


def test_req_srv_05_requests_are_validated_and_bounded(
    platform: Platform, servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = platform
    cred = servers.credential("gitlab")
    gitlab = servers.id["gitlab"]
    inspect(p, {}, expect=422)
    inspect(p, {"credential_id": cred, "git_server_id": gitlab, "secret": TOKEN}, expect=422)
    inspect(p, {"git_server_id": gitlab}, expect=422)
    inspect(p, {"git_server_id": "nope", "secret": TOKEN}, expect=422)
    inspect(p, {"git_server_id": gitlab, "secret": TOKEN, "kind": "ssh_key"}, expect=422)
    inspect(p, {"git_server_id": gitlab, "secret": TOKEN, "repo_path": "../x"}, expect=422)
    # Username/password: no token API, so only a connection test.
    inspect(p, {"git_server_id": gitlab, "secret": TOKEN, "kind": "basic"}, expect=422)
    inspect(
        p,
        {"git_server_id": gitlab, "secret": TOKEN, "kind": "basic", "repo_path": "src.git"},
    )

    monkeypatch.setattr(inspection_service, "MAX_PER_TEAM", 2)
    inspect(p, {"git_server_id": gitlab, "secret": TOKEN, "api": True})
    out = inspect(p, {"git_server_id": gitlab, "secret": TOKEN, "api": True}, expect=429)
    assert out["error_code"] == "TOO_MANY_REQUESTS"

    # Finished results count toward the overall bound until they are dropped.
    p.agent.credential_task_once()
    monkeypatch.setattr(inspection_service, "MAX_STORED", 2)
    inspect(p, {"git_server_id": gitlab, "secret": TOKEN, "api": True}, expect=429)


def test_req_srv_05_server_access_is_required(platform: Platform, servers: Servers) -> None:
    p = platform
    cred = servers.credential("gitlab")
    p.api.put(
        f"/api/v1/admin/git-servers/{servers.id['gitlab']}/team-access",
        {"team": "alpha", "access": "visible"},
    )
    inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True}, expect=422)
    inspect(p, {"credential_id": cred}, expect=422)
