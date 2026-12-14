from __future__ import annotations

import base64
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from code_syncer.server.api import auth as auth_api
from code_syncer.server.app import create_app
from code_syncer.server.bootstrap import ensure_builtin_worker, ensure_initial_admin
from code_syncer.server.config import Settings
from code_syncer.server.services import inspections as inspection_service
from code_syncer.server.services import webhooks as webhook_service
from code_syncer.worker.agent import WorkerAgent
from code_syncer.worker.client import WorkerClient
from tests.integration.git_server import GitHttpServer, running_server

TOKEN = "tok-Secret-4f9c2e7a1b"  # credential secret that must never leak (M1 #7)
GIT_USER = "syncer"


@pytest.fixture
def git_server(tmp_path: Path) -> Iterator[GitHttpServer]:
    yield from running_server(tmp_path / "git", {GIT_USER: TOKEN})


@pytest.fixture
def plain_git_server(tmp_path: Path) -> Iterator[GitHttpServer]:
    yield from running_server(tmp_path / "plain-git", {GIT_USER: TOKEN}, tls=False)


@pytest.fixture
def settings(tmp_path: Path, database_url: str) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        database_url=database_url,
        master_key=os.urandom(32),
        lease_seconds=90,
        retry_base_seconds=0.0,
        run_background=False,
    )


@pytest.fixture
def master_key_env(monkeypatch: pytest.MonkeyPatch) -> str:
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("CODE_SYNCER_MASTER_KEY", key)
    return key


@dataclass
class Api:
    client: TestClient
    csrf: str = ""
    seen: list[str] = field(default_factory=list)

    def call(self, method: str, path: str, expect: int | None = None, **kwargs: Any) -> Any:
        headers = kwargs.pop("headers", {})
        if self.csrf:
            headers.setdefault("X-CSRF-Token", self.csrf)
        response = self.client.request(method, path, headers=headers, **kwargs)
        self.seen.append(response.text)
        if expect is not None:
            assert response.status_code == expect, response.text
        if response.content and response.headers.get("content-type", "").startswith(
            "application/json"
        ):
            return response.json()
        return response.text

    def get(self, path: str, expect: int | None = 200, **kw: Any) -> Any:
        return self.call("GET", path, expect, **kw)

    def post(self, path: str, json: Any = None, expect: int | None = None, **kw: Any) -> Any:
        return self.call("POST", path, expect, json=json, **kw)

    def put(self, path: str, json: Any = None, expect: int | None = 200, **kw: Any) -> Any:
        return self.call("PUT", path, expect, json=json, **kw)

    def login(self, username: str, password: str) -> Any:
        me = self.post(
            "/api/v1/auth/login", {"username": username, "password": password}, expect=200
        )
        self.csrf = me["csrf_token"]
        return me


@dataclass
class Platform:
    app: FastAPI
    settings: Settings
    api: Api
    agent: WorkerAgent
    team: str = "alpha"

    def t(self, path: str) -> str:
        return f"/api/v1/teams/{self.team}{path}"

    def new_api(self) -> Api:
        return Api(TestClient(self.app), seen=self.api.seen)


@pytest.fixture
def platform(settings: Settings, tmp_path: Path) -> Iterator[Platform]:
    auth_api._failures.clear()  # login throttle is process-wide
    webhook_service.throttle.entries.clear()  # so is the webhook one
    inspection_service.store.tasks.clear()  # and credential inspections
    app = create_app(settings)
    with TestClient(app) as client:
        with app.state.sessionmaker() as db:
            created = ensure_initial_admin(db)
            assert created is not None
            token = ensure_builtin_worker(db)
        username, password = created
        api = Api(client)
        api.login(username, password)
        api.post(
            "/api/v1/auth/password",
            {"old_password": password, "new_password": "correct horse battery"},
            expect=204,
        )
        api.post("/api/v1/admin/teams", {"slug": "alpha", "name": "Alpha"}, expect=201)
        api.put("/api/v1/admin/teams/alpha/members", {"username": username, "role": "owner"})
        worker_http = TestClient(app)
        agent = WorkerAgent(
            WorkerClient("http://testserver", token, http=worker_http), tmp_path / "cache"
        )
        try:
            yield Platform(app=app, settings=settings, api=api, agent=agent)
        finally:
            agent.close()


@dataclass
class SyncSetup:
    server_id: str
    credential_id: str


def register_git_server(p: Platform, git: GitHttpServer, secret: str = TOKEN) -> SyncSetup:
    api = p.api
    zone = api.post("/api/v1/admin/zones", {"name": "internal"}, expect=201)
    server = api.post(
        "/api/v1/admin/git-servers",
        {
            "name": "local-git",
            "provider": "generic",
            "http_url": git.url,
            "zone_id": zone["id"],
            "ca_bundle": git.ca_pem if git.url.startswith("https://") else None,
            "default_access": "write",
        },
        expect=201,
    )
    cred = api.post(
        p.t("/credentials"),
        {
            "name": "syncer-token",
            "git_server_id": server["id"],
            "kind": "token",
            "username": GIT_USER,
            "secret": secret,
        },
        expect=201,
    )
    return SyncSetup(server_id=server["id"], credential_id=cred["id"])


def remote(setup: SyncSetup, name: str, role: str, repo: str) -> dict[str, Any]:
    return {
        "name": name,
        "role": role,
        "git_server_id": setup.server_id,
        "repo_path": repo,
        "credential_id": setup.credential_id,
    }
