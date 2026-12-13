"""Team authorization matrix (REQ-TEAM-01, REQ-TEAM-02, design §5.1/§5.2).

Every route under ``/api/v1/teams/{team}`` is registered below with the lowest role
allowed to use it and a request that role must be able to make. A route that is not
registered fails ``test_every_team_route_is_in_the_matrix``, so new endpoints cannot
ship without an authorization test.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.routing import APIRoute

from code_syncer.server.api import notify as notify_api
from code_syncer.server.api import team as team_api
from code_syncer.server.team_scope import Role
from tests.integration.conftest import Api, Platform

TEAM = "gamma"
OTHER = "beta"
PREFIX = "/api/v1/teams/{team}"
ROLES = ("viewer", "operator", "maintainer", "owner")
HOOK = "https://hooks.example.invalid/x"  # never reached in a way that matters here


def _member(p: Platform, username: str, team: str, role: str) -> Api:
    created = p.api.post("/api/v1/admin/users", {"username": username}, expect=201)
    p.api.put(f"/api/v1/admin/teams/{team}/members", {"username": username, "role": role})
    api = Api(p.new_api().client)
    api.login(username, created["initial_password"])
    api.post(
        "/api/v1/auth/password",
        {"old_password": created["initial_password"], "new_password": f"{username} pass 1234"},
        expect=204,
    )
    return api


@dataclass
class World:
    """Team ``gamma`` with one member per role; the platform admin is not a member.
    ``stranger`` owns team ``beta`` and nothing in ``gamma``."""

    p: Platform
    users: dict[str, Api]
    stranger: Api
    server_id: str
    credential_id: str
    job_id: str
    run_id: str
    counter: Iterator[int] = field(default_factory=itertools.count)

    @property
    def owner(self) -> Api:
        return self.users["owner"]

    def path(self, template: str, team: str = TEAM, **params: str) -> str:
        return template.replace("{team}", team).format(**params)

    def new_credential(self) -> str:
        cred: dict[str, Any] = self.owner.post(
            f"/api/v1/teams/{TEAM}/credentials",
            {
                "name": f"cred-{next(self.counter)}",
                "git_server_id": self.server_id,
                "kind": "token",
                "username": "u",
                "secret": "s3cret",
            },
            expect=201,
        )
        return str(cred["id"])

    def job_body(self, name: str) -> dict[str, Any]:
        def remote(name: str, role: str, repo: str) -> dict[str, Any]:
            return {
                "name": name,
                "role": role,
                "git_server_id": self.server_id,
                "repo_path": repo,
                "credential_id": self.credential_id,
            }

        return {
            "name": name,
            "rules": [{"source_pattern": "refs/heads/*"}],
            "remotes": [remote("s", "source", "a.git"), remote("d", "target", f"{name}.git")],
        }

    def new_channel(self) -> str:
        out = self.owner.post(
            f"/api/v1/teams/{TEAM}/notify-channels",
            {"name": f"ch-{next(self.counter)}", "kind": "webhook", "url": HOOK},
            expect=201,
        )
        return str(out["id"])

    def new_job(self) -> str:
        out = self.owner.post(
            f"/api/v1/teams/{TEAM}/jobs", self.job_body(f"job-{next(self.counter)}"), expect=201
        )
        return str(out["job"]["id"])

    def new_webhook_job(self) -> str:
        job = self.new_job()
        self.owner.put(f"/api/v1/teams/{TEAM}/jobs/{job}/webhook", {}, expect=201)
        return job

    def inspection_body(self) -> dict[str, Any]:
        self.p.agent.client.heartbeat(0)  # an online worker covers the zone
        # Through the platform API: the credential does not use it yet (ADR-0020).
        return {"credential_id": self.credential_id, "api": True}

    def new_inspection(self) -> str:
        body = self.inspection_body()
        out = self.owner.post(f"/api/v1/teams/{TEAM}/credential-inspections", body, expect=202)
        return str(out["id"])

    def new_member(self) -> str:
        name = f"extra{next(self.counter)}"
        created = self.p.api.post("/api/v1/admin/users", {"username": name}, expect=201)
        self.owner.put(
            f"/api/v1/teams/{TEAM}/members", {"username": name, "role": "viewer"}, expect=200
        )
        return str(created["user"]["id"])


@pytest.fixture
def world(platform: Platform, master_key_env: str) -> World:
    p = platform
    p.api.post("/api/v1/admin/teams", {"slug": TEAM, "name": "Gamma"}, expect=201)
    p.api.post("/api/v1/admin/teams", {"slug": OTHER, "name": "Beta"}, expect=201)
    users = {role: _member(p, role, TEAM, role) for role in ROLES}
    stranger = _member(p, "stranger", OTHER, "owner")
    zone = p.api.post("/api/v1/admin/zones", {"name": "z"}, expect=201)
    server = p.api.post(
        "/api/v1/admin/git-servers",
        {
            "name": "git",
            "provider": "gitlab",  # so that jobs can have webhooks
            "http_url": "http://git.invalid",
            "zone_id": zone["id"],
            "default_access": "write",
        },
        expect=201,
    )
    w = World(p, users, stranger, server["id"], "", "", "")
    w.credential_id = w.new_credential()
    w.job_id = w.new_job()
    w.run_id = users["owner"].post(
        w.path(PREFIX + "/jobs/{job}/sync", job=w.job_id), {}, expect=202
    )["run_id"]
    return w


@dataclass
class Call:
    method: str
    path: str
    json: Any = None
    headers: dict[str, str] = field(default_factory=dict)


Build = Callable[[World, str], Call]  # (world, team slug) -> request


def _job_put(w: World, team: str) -> Call:
    job = w.owner.get(w.path(PREFIX + "/jobs/{j}", j=w.job_id))
    body = w.job_body(job["name"])
    return Call(
        "PUT",
        w.path(PREFIX + "/jobs/{j}", team, j=w.job_id),
        body,
        {"If-Match": f'"{job["version"]}"'},
    )


MATRIX: dict[tuple[str, str], tuple[Role, Build]] = {
    ("GET", "/members"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/members", t)),
    ),
    ("PUT", "/members"): (
        Role.OWNER,
        lambda w, t: Call(
            "PUT", w.path(PREFIX + "/members", t), {"username": "viewer", "role": "viewer"}
        ),
    ),
    ("DELETE", "/members/{user_id}"): (
        Role.OWNER,
        lambda w, t: Call("DELETE", w.path(PREFIX + "/members/{u}", t, u=w.new_member())),
    ),
    ("GET", "/git-servers"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/git-servers", t)),
    ),
    ("GET", "/credentials"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/credentials", t)),
    ),
    ("GET", "/credentials/{credential_id}"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/credentials/{c}", t, c=w.credential_id)),
    ),
    ("POST", "/credential-inspections"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "POST", w.path(PREFIX + "/credential-inspections", t), w.inspection_body()
        ),
    ),
    ("GET", "/credential-inspections/{task_id}"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "GET", w.path(PREFIX + "/credential-inspections/{i}", t, i=w.new_inspection())
        ),
    ),
    ("POST", "/credentials"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "POST",
            w.path(PREFIX + "/credentials", t),
            {
                "name": f"new-{next(w.counter)}",
                "git_server_id": w.server_id,
                "kind": "token",
                "username": "u",
                "secret": "x",
            },
        ),
    ),
    ("PATCH", "/credentials/{credential_id}"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "PATCH",
            w.path(PREFIX + "/credentials/{c}", t, c=w.credential_id),
            {"username": "u2"},
        ),
    ),
    ("DELETE", "/credentials/{credential_id}"): (
        Role.MAINTAINER,
        lambda w, t: Call("DELETE", w.path(PREFIX + "/credentials/{c}", t, c=w.new_credential())),
    ),
    ("GET", "/notify-channels"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/notify-channels", t)),
    ),
    ("POST", "/notify-channels"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "POST",
            w.path(PREFIX + "/notify-channels", t),
            {"name": f"new-{next(w.counter)}", "kind": "webhook", "url": HOOK},
        ),
    ),
    ("PATCH", "/notify-channels/{channel_id}"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "PATCH",
            w.path(PREFIX + "/notify-channels/{c}", t, c=w.new_channel()),
            {"enabled": False},
        ),
    ),
    ("DELETE", "/notify-channels/{channel_id}"): (
        Role.MAINTAINER,
        lambda w, t: Call("DELETE", w.path(PREFIX + "/notify-channels/{c}", t, c=w.new_channel())),
    ),
    ("POST", "/notify-channels/{channel_id}/test"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "POST", w.path(PREFIX + "/notify-channels/{c}/test", t, c=w.new_channel())
        ),
    ),
    ("GET", "/jobs"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/jobs", t)),
    ),
    ("POST", "/jobs"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "POST", w.path(PREFIX + "/jobs", t), w.job_body(f"new-{next(w.counter)}")
        ),
    ),
    ("GET", "/jobs/{job_id}"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/jobs/{j}", t, j=w.job_id)),
    ),
    ("PUT", "/jobs/{job_id}"): (Role.MAINTAINER, _job_put),
    ("DELETE", "/jobs/{job_id}"): (
        Role.MAINTAINER,
        lambda w, t: Call("DELETE", w.path(PREFIX + "/jobs/{j}", t, j=w.new_job())),
    ),
    ("GET", "/jobs/{job_id}/revisions"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/jobs/{j}/revisions", t, j=w.job_id)),
    ),
    ("GET", "/jobs/{job_id}/revisions/{number}"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/jobs/{j}/revisions/1", t, j=w.job_id)),
    ),
    ("GET", "/jobs/{job_id}/webhook"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/jobs/{j}/webhook", t, j=w.new_webhook_job())),
    ),
    ("PUT", "/jobs/{job_id}/webhook"): (
        Role.MAINTAINER,
        lambda w, t: Call("PUT", w.path(PREFIX + "/jobs/{j}/webhook", t, j=w.new_job()), {}),
    ),
    ("POST", "/jobs/{job_id}/webhook/secret"): (
        Role.MAINTAINER,
        lambda w, t: Call(
            "POST", w.path(PREFIX + "/jobs/{j}/webhook/secret", t, j=w.new_webhook_job()), {}
        ),
    ),
    ("DELETE", "/jobs/{job_id}/webhook"): (
        Role.MAINTAINER,
        lambda w, t: Call("DELETE", w.path(PREFIX + "/jobs/{j}/webhook", t, j=w.new_webhook_job())),
    ),
    ("POST", "/jobs/{job_id}/sync"): (
        Role.OPERATOR,
        lambda w, t: Call("POST", w.path(PREFIX + "/jobs/{j}/sync", t, j=w.job_id), {}),
    ),
    ("POST", "/sync"): (
        Role.OPERATOR,
        lambda w, t: Call("POST", w.path(PREFIX + "/sync", t), {"job_ids": [w.job_id]}),
    ),
    ("GET", "/runs"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/runs", t)),
    ),
    ("GET", "/runs/{run_id}"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/runs/{r}", t, r=w.run_id)),
    ),
    ("GET", "/runs/{run_id}/results"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/runs/{r}/results", t, r=w.run_id)),
    ),
    ("GET", "/jobs/{job_id}/refs"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/jobs/{j}/refs", t, j=w.job_id)),
    ),
    ("GET", "/runs/{run_id}/log"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/runs/{r}/log", t, r=w.run_id)),
    ),
    ("POST", "/runs/{run_id}/cancel"): (
        Role.OPERATOR,
        lambda w, t: Call("POST", w.path(PREFIX + "/runs/{r}/cancel", t, r=w.run_id)),
    ),
    ("GET", "/audit-logs"): (
        Role.OPERATOR,
        lambda w, t: Call("GET", w.path(PREFIX + "/audit-logs", t)),
    ),
    ("GET", "/changes"): (
        Role.VIEWER,
        lambda w, t: Call("GET", w.path(PREFIX + "/changes", t)),
    ),
}


def _send(api: Api, call: Call) -> tuple[int, Any]:
    response = api.client.request(
        call.method,
        call.path,
        json=call.json,
        headers={"X-CSRF-Token": api.csrf, **call.headers},
    )
    body = (
        response.json()
        if response.content
        and response.headers.get("content-type", "").startswith("application/json")
        else response.text
    )
    return response.status_code, body


def test_every_team_route_is_in_the_matrix() -> None:
    """Design §5.2: an unregistered team endpoint fails here."""
    routers = (team_api.router, notify_api.team_router)
    assert all(r.prefix == PREFIX for r in routers)
    routes = {
        (method, route.path.removeprefix(PREFIX))
        for router in routers
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    }
    assert routes == set(MATRIX)


@pytest.mark.parametrize("key", list(MATRIX), ids=lambda k: f"{k[0]} {k[1]}")
def test_req_team_02_role_matrix(world: World, key: tuple[str, str]) -> None:
    """REQ-TEAM-02: below the lowest allowed role 403; non-members 404; that role succeeds."""
    minimum, build = MATRIX[key]
    call = build(world, TEAM)
    for name in ROLES:
        role = Role[name.upper()]
        if role < minimum:
            status, body = _send(world.users[name], call)
            assert (status, body["error_code"]) == (403, "FORBIDDEN"), (name, body)
    # REQ-TEAM-01: platform admins and members of other teams cannot tell the team exists.
    for outsider in (world.p.api, world.stranger):
        status, body = _send(outsider, call)
        assert status == 404, body
    status, body = _send(world.users[minimum.name.lower()], call)
    assert 200 <= status < 300, body


@pytest.mark.parametrize("key", [k for k in MATRIX if "{" in k[1]], ids=lambda k: f"{k[0]} {k[1]}")
def test_req_team_01_objects_of_another_team_are_not_found(
    world: World, key: tuple[str, str]
) -> None:
    """REQ-TEAM-01: gamma's object ids under beta's path, by beta's owner: 404.
    Routes whose path names a team object are the ones with a path parameter."""
    _, build = MATRIX[key]
    call = build(world, OTHER)
    status, body = _send(world.stranger, call)
    assert status == 404, body
