"""GitLab webhooks: management and receiving (REQ-TRG-03, design §9.6).

Payloads come from ``tests/fixtures/gitlab/``, trimmed from GitLab's documented
examples; they have not been checked against a real GitLab (design §9.6).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from code_syncer.server.models import AuditLog, Run, RunTrigger, Webhook
from code_syncer.server.net import ServerUrl
from code_syncer.server.services import webhooks as webhook_service
from tests.integration.conftest import GIT_USER, TOKEN, Platform
from tests.integration.git_server import GitHttpServer
from tests.integration.test_polling import _put

FIXTURES = Path(__file__).parent.parent / "fixtures" / "gitlab"
PUSH = json.loads((FIXTURES / "push.json").read_text())
TAG_PUSH = json.loads((FIXTURES / "tag_push.json").read_text())


class Lab:
    """A gitlab-provider git server (backed by the test server) and a job on it."""

    def __init__(self, p: Platform, git: GitHttpServer) -> None:
        self.p, self.git = p, git
        zone = p.api.post("/api/v1/admin/zones", {"name": "lab"}, expect=201)
        self.servers: dict[str, str] = {}
        self.creds: dict[str, str] = {}
        for provider in ("gitlab", "generic"):
            server = p.api.post(
                "/api/v1/admin/git-servers",
                {
                    "name": f"{provider}-git",
                    "provider": provider,
                    "http_url": git.url,
                    "zone_id": zone["id"],
                    "ca_bundle": git.ca_pem,
                    "default_access": "write",
                },
                expect=201,
            )
            cred = p.api.post(
                p.t("/credentials"),
                {
                    "name": f"{provider}-token",
                    "git_server_id": server["id"],
                    "kind": "token",
                    "username": GIT_USER,
                    "secret": TOKEN,
                },
                expect=201,
            )
            self.servers[provider], self.creds[provider] = server["id"], cred["id"]

    def job(self, name: str, provider: str = "gitlab", rules: list[Any] | None = None) -> str:
        access = {
            "git_server_id": self.servers[provider],
            "credential_id": self.creds[provider],
        }
        out = self.p.api.post(
            self.p.t("/jobs"),
            {
                "name": name,
                "remotes": [
                    {**access, "name": "s", "role": "source", "repo_path": "src.git"},
                    {**access, "name": "d", "role": "target", "repo_path": "dst.git"},
                ],
                "rules": rules or [{"source_pattern": "refs/heads/*"}],
            },
            expect=201,
        )
        return str(out["job"]["id"])

    def hook(self, job_id: str) -> dict[str, Any]:
        out: dict[str, Any] = self.p.api.put(self.p.t(f"/jobs/{job_id}/webhook"), {}, expect=201)
        return out


@pytest.fixture
def lab(platform: Platform, git_server: GitHttpServer) -> Lab:
    git_server.create_repo("src")
    git_server.create_repo("dst")
    git_server.set_ref("src.git", "refs/heads/main", git_server.commit("src.git", "c1"))
    return Lab(platform, git_server)


def deliver(
    p: Platform,
    url: str,
    secret: str,
    payload: Any = PUSH,
    event: str = "Push Hook",
    *,
    source: str = "testclient",
    **kw: Any,
) -> Any:
    """POST a delivery as GitLab would: no session, no CSRF token."""
    client = TestClient(p.app, client=(source, 50000))
    headers = {"X-Gitlab-Token": secret, "X-Gitlab-Event": event, **kw.pop("headers", {})}
    if "content" not in kw:
        kw["content"] = json.dumps(payload).encode()
    return client.post(url, headers={"Content-Type": "application/json", **headers}, **kw)


def _runs(p: Platform, job_id: str) -> list[tuple[str, list[str], list[str] | None]]:
    """(status, trigger types, scope) of the job's runs, oldest first."""
    with p.app.state.sessionmaker() as db:
        runs = db.scalars(select(Run).where(Run.job_id == job_id).order_by(Run.created_at)).all()
        return [
            (
                r.status,
                list(db.scalars(select(RunTrigger.type).where(RunTrigger.run_id == r.id))),
                r.scope,
            )
            for r in runs
        ]


def _hook_out(p: Platform, job_id: str) -> dict[str, Any]:
    out: dict[str, Any] = p.api.get(p.t(f"/jobs/{job_id}/webhook"))
    return out


def test_req_trg_03_gitlab_push_triggers_a_run_for_the_pushed_ref(
    platform: Platform, lab: Lab, git_server: GitHttpServer
) -> None:
    p, git = platform, git_server
    job = lab.job("j")
    created = lab.hook(job)
    assert created["provider"] == "gitlab" and created["enabled"] is True
    assert created["url"].startswith("/hooks/gitlab/")  # no server URL configured
    secret = created["secret"]
    assert len(secret) >= 32

    shown = _hook_out(p, job)
    assert "secret" not in shown and shown["url"] == created["url"]
    assert shown["last_delivery_at"] is None

    git.set_ref("src.git", "refs/heads/dev", git.commit("src.git", "dev"))
    r = deliver(p, created["url"], secret, {**PUSH, "ref": "refs/heads/dev"})
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert _runs(p, job) == [("queued", ["webhook"], ["refs/heads/dev"])]
    assert _hook_out(p, job)["last_delivery_result"] == "triggered"

    assert p.agent.run_once() == 1
    assert _runs(p, job)[0][0] == "succeeded"
    assert git.refs("dst.git") == {"refs/heads/dev": git.refs("src.git")["refs/heads/dev"]}

    # A tag push the rules do not watch: same answer, no run.
    r = deliver(p, created["url"], secret, TAG_PUSH, "Tag Push Hook")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert len(_runs(p, job)) == 1
    assert _hook_out(p, job)["last_delivery_result"] == "ignored"
    assert TOKEN not in "".join(p.api.seen)


def test_req_trg_03_watched_tag_push_is_mapped_by_the_rules(
    platform: Platform, lab: Lab, git_server: GitHttpServer
) -> None:
    p, git = platform, git_server
    job = lab.job("j", rules=[{"source_pattern": "refs/tags/*"}])
    hook = lab.hook(job)
    git.set_ref("src.git", "refs/tags/v1.0.0", git.commit("src.git", "t"))
    r = deliver(p, hook["url"], hook["secret"], TAG_PUSH, "Tag Push Hook")
    assert r.status_code == 200
    assert _runs(p, job) == [("queued", ["webhook"], ["refs/tags/v1.0.0"])]


def test_req_trg_03_ignored_deliveries_look_the_same(platform: Platform, lab: Lab) -> None:
    p = platform
    job = lab.job("j")
    hook = lab.hook(job)
    url, secret = hook["url"], hook["secret"]

    cases: list[tuple[Any, str]] = [
        ({**PUSH, "ref": "refs/merge-requests/1/head"}, "Push Hook"),  # not in the rules
        ({"object_kind": "issue"}, "Issue Hook"),  # an event we do not handle
    ]
    for payload, event in cases:
        r = deliver(p, url, secret, payload, event)
        assert (r.status_code, r.json()) == (200, {"status": "ok"}), event

    # Disabled webhook.
    p.api.put(p.t(f"/jobs/{job}/webhook"), {"enabled": False}, expect=200)
    assert _hook_out(p, job)["enabled"] is False
    r = deliver(p, url, secret)
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    p.api.put(p.t(f"/jobs/{job}/webhook"), {"enabled": True}, expect=200)

    # Disabled job.
    _put(p, job, enabled=False)
    r = deliver(p, url, secret)
    assert (r.status_code, r.json()) == (200, {"status": "ok"})
    assert _runs(p, job) == []
    assert _hook_out(p, job)["last_delivery_result"] == "ignored"


def test_req_trg_03_source_moved_off_gitlab_is_ignored(platform: Platform, lab: Lab) -> None:
    p = platform
    job = lab.job("j")
    hook = lab.hook(job)
    remotes = [
        {
            "name": n,
            "role": role,
            "git_server_id": lab.servers["generic"],
            "repo_path": repo,
            "credential_id": lab.creds["generic"],
        }
        for n, role, repo in (("s", "source", "src.git"), ("d", "target", "dst.git"))
    ]
    _put(p, job, remotes=remotes)
    r = deliver(p, hook["url"], hook["secret"])
    assert r.status_code == 200
    assert _runs(p, job) == []


def test_req_trg_03_rejected_deliveries(platform: Platform, lab: Lab) -> None:
    p = platform
    job = lab.job("j")
    hook = lab.hook(job)
    url, secret = hook["url"], hook["secret"]
    public_id = url.rsplit("/", 1)[1]

    assert deliver(p, url, "wrong").status_code == 401
    assert deliver(p, url, "", headers={"X-Gitlab-Token": ""}).status_code == 401
    assert deliver(p, f"/hooks/gitlab/{'x' * 43}", secret).status_code == 401
    assert deliver(p, f"/hooks/generic/{public_id}", secret).status_code == 401
    assert deliver(p, f"/hooks/github/{public_id}", secret).status_code == 401
    body = deliver(p, url, "wrong").json()
    assert body["error_code"] == "WEBHOOK_REJECTED"

    # Malformed bodies from a sender that knows the secret.
    assert deliver(p, url, secret, content=b"{not json").status_code == 400
    assert deliver(p, url, secret, {"object_kind": "tag_push", "ref": "x"}).status_code == 400
    assert deliver(p, url, secret, {**PUSH, "ref": "main"}).status_code == 400
    assert deliver(p, url, secret, {**PUSH, "ref": "refs/heads/a..b"}).status_code == 400
    assert deliver(p, url, secret, content=b"[" * 100_000).status_code == 400  # too deep

    # Too large: refused before anything else.
    big = b"x" * (webhook_service.MAX_BODY + 1)
    assert deliver(p, url, secret, content=big).status_code == 413
    assert _runs(p, job) == []


def test_req_trg_03_rotation_and_deletion_revoke_the_old_secret(
    platform: Platform, lab: Lab
) -> None:
    p = platform
    job = lab.job("j")
    hook = lab.hook(job)
    url, old = hook["url"], hook["secret"]

    # A second PUT does not mint a new secret.
    again = p.api.put(p.t(f"/jobs/{job}/webhook"), {}, expect=200)
    assert "secret" not in again
    p.api.put(p.t(f"/jobs/{job}/webhook"), {"enabled": False}, expect=200)
    p.api.put(p.t(f"/jobs/{job}/webhook"), {"enabled": True}, expect=200)

    rotated = p.api.post(p.t(f"/jobs/{job}/webhook/secret"), {}, expect=200)
    assert rotated["url"] == url and rotated["secret"] != old
    assert deliver(p, url, old).status_code == 401
    assert deliver(p, url, rotated["secret"]).status_code == 200

    p.api.call("DELETE", p.t(f"/jobs/{job}/webhook"), 204)
    p.api.get(p.t(f"/jobs/{job}/webhook"), expect=404)
    assert deliver(p, url, rotated["secret"]).status_code == 401

    # A new webhook gets a new address.
    fresh = lab.hook(job)
    assert fresh["url"] != url

    # Deleting the job takes its webhook with it.
    p.api.call("DELETE", p.t(f"/jobs/{job}"), 204)
    assert deliver(p, fresh["url"], fresh["secret"]).status_code == 401
    with p.app.state.sessionmaker() as db:
        assert db.scalars(select(Webhook).where(Webhook.deleted_at.is_(None))).all() == []
        actions = set(db.scalars(select(AuditLog.action).where(AuditLog.object_type == "webhook")))
        updates = db.scalars(select(AuditLog).where(AuditLog.action == "webhook.update")).all()
        assert sorted(bool((u.before or {})["enabled"]) for u in updates) == [False, True]
    assert actions == {
        "webhook.create",
        "webhook.update",
        "webhook.rotate_secret",
        "webhook.delete",
    }


def test_req_trg_03_webhook_needs_a_source_that_can_send_one(platform: Platform, lab: Lab) -> None:
    p = platform
    job = lab.job("j", provider="generic")
    p.api.put(p.t(f"/jobs/{job}/webhook"), {}, expect=422)
    p.api.get(p.t(f"/jobs/{job}/webhook"), expect=404)


def test_req_trg_03_webhook_url_uses_the_server_url(platform: Platform, lab: Lab) -> None:
    p = platform
    job = lab.job("j")
    lab.hook(job)
    p.settings.server_url = ServerUrl.parse("https://sync.example.com/")
    assert _hook_out(p, job)["url"].startswith("https://sync.example.com/hooks/gitlab/")


def test_req_trg_03_failures_are_throttled_per_webhook_and_source(
    platform: Platform, lab: Lab
) -> None:
    p = platform
    a, b = lab.hook(lab.job("a")), lab.hook(lab.job("b"))
    for _ in range(webhook_service.FAILURE_LIMIT):
        assert deliver(p, a["url"], "stale", source="10.0.0.1").status_code == 401
    # Refused even with the right secret, but only for that webhook from that source:
    # a stale secret on one project must not block the rest of the same GitLab.
    assert deliver(p, a["url"], a["secret"], source="10.0.0.1").status_code == 429
    assert deliver(p, a["url"], a["secret"], source="10.0.0.2").status_code == 200
    assert deliver(p, b["url"], b["secret"], source="10.0.0.1").status_code == 200

    # Guessing addresses throttles the source as a whole.
    for i in range(webhook_service.FAILURE_LIMIT):
        assert deliver(p, f"/hooks/gitlab/guess{i}", "x", source="10.0.0.3").status_code == 401
    assert deliver(p, b["url"], b["secret"], source="10.0.0.3").status_code == 429


def test_req_trg_03_only_the_enabled_source_decides(platform: Platform, lab: Lab) -> None:
    """A disabled source remote on another server does not count (design §9.6)."""
    p = platform
    gitlab = {"git_server_id": lab.servers["gitlab"], "credential_id": lab.creds["gitlab"]}
    generic = {"git_server_id": lab.servers["generic"], "credential_id": lab.creds["generic"]}
    out = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                {
                    **generic,
                    "name": "old",
                    "role": "source",
                    "repo_path": "src.git",
                    "enabled": False,
                },
                {**gitlab, "name": "s", "role": "source", "repo_path": "src.git"},
                {**gitlab, "name": "d", "role": "target", "repo_path": "dst.git"},
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )
    job = str(out["job"]["id"])
    hook = lab.hook(job)
    assert deliver(p, hook["url"], hook["secret"]).status_code == 200
    assert [r[1] for r in _runs(p, job)] == [["webhook"]]

    # The reverse: a generic source with a disabled GitLab one cannot have a webhook.
    out = p.api.post(
        p.t("/jobs"),
        {
            "name": "k",
            "remotes": [
                {
                    **gitlab,
                    "name": "old",
                    "role": "source",
                    "repo_path": "src.git",
                    "enabled": False,
                },
                {**generic, "name": "s", "role": "source", "repo_path": "src.git"},
                {**generic, "name": "d", "role": "target", "repo_path": "dst.git"},
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )
    p.api.put(p.t(f"/jobs/{out['job']['id']}/webhook"), {}, expect=422)


def test_failure_throttle_refuses_untracked_sources_when_full() -> None:
    t = webhook_service.FailureThrottle(limit=2, window=300.0, max_keys=2)
    t.record("a")
    t.record("b")
    assert not t.throttled("a")
    assert t.throttled("c")  # cannot be tracked, so not let through unlimited
    t.record("c")
    assert "c" not in t.entries
    t.record("a")
    assert t.throttled("a")
