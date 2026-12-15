"""M1 acceptance #1 and auth/isolation basics."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from code_syncer.server.bootstrap import reset_password
from tests.integration.conftest import Api, Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer
from tests.integration.ports import free_port
from tests.integration.processes import AdminHttp, Proc


@pytest.fixture
def all_in_one(tmp_path: Path, master_key_env: str, database_url: str) -> Iterator[Proc]:
    port = free_port()
    proc = Proc(
        ["all-in-one", "--data-dir", str(tmp_path / "data"), "--port", str(port)],
        {"CODE_SYNCER_MASTER_KEY": master_key_env, "CODE_SYNCER_DATABASE__URL": database_url},
        url=f"http://127.0.0.1:{port}",
    )
    try:
        yield proc
    finally:
        proc.stop()


def test_m1_all_in_one_bootstrap_and_sync(
    all_in_one: Proc, git_server: GitHttpServer, request: pytest.FixtureRequest
) -> None:
    """M1 #1 (REQ-TEAM-03, REQ-NFR-01): empty data dir -> migrated, admin printed, sync works."""
    username = all_in_one.wait_for(r"username: (\S+)").group(1)
    password = all_in_one.wait_for(r"password: (\S+)").group(1)
    all_in_one.wait_for(r"Uvicorn running")
    base_url = all_in_one.url

    with httpx.Client(base_url=base_url, timeout=10) as http:
        me = http.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert me.status_code == 200 and me.json()["user"]["must_change_password"]
        assert http.get("/api/v1/me").json()["error_code"] == "PASSWORD_CHANGE_REQUIRED"
        assert http.get("/api/v1/admin/teams").status_code == 403

    admin = AdminHttp.first_login(base_url, username, password)
    request.addfinalizer(admin.close)
    assert admin.call("GET", "/api/v1/me")["user"]["username"] == username
    git_server.create_repo("src")
    git_server.create_repo("dst")
    git_server.set_ref("src.git", "refs/heads/main", git_server.commit("src.git", "c1"))
    target = admin.setup_job(git_server)
    assert admin.sync_and_wait(target.job_id)["status"] == "succeeded"
    assert git_server.refs("dst.git") == git_server.refs("src.git")
    workers = admin.call("GET", "/api/v1/admin/workers")["items"]
    assert [(w["name"], w["builtin"], w["tls_verify"]) for w in workers] == [
        ("builtin", True, "loopback-http")
    ]


def test_all_in_one_on_a_specific_address_reaches_its_builtin_worker(
    tmp_path: Path,
    master_key_env: str,
    database_url: str,
    git_server: GitHttpServer,
    request: pytest.FixtureRequest,
) -> None:
    """Design §10.1: listening on one address, the builtin worker dials that address.

    127.0.0.2 is a loopback address the Server alone listens on: a worker dialling
    127.0.0.1 instead would never claim the run.
    """
    port = free_port()
    proc = Proc(
        [
            "all-in-one",
            "--data-dir",
            str(tmp_path / "data"),
            "--host",
            "127.0.0.2",
            *("--port", str(port)),
        ],
        {"CODE_SYNCER_MASTER_KEY": master_key_env, "CODE_SYNCER_DATABASE__URL": database_url},
    )
    request.addfinalizer(proc.stop)
    username = proc.wait_for(r"username: (\S+)").group(1)
    password = proc.wait_for(r"password: (\S+)").group(1)
    proc.wait_for(r"Uvicorn running on http://127\.0\.0\.2:")
    admin = AdminHttp.first_login(f"http://127.0.0.2:{port}", username, password)
    request.addfinalizer(admin.close)
    git_server.create_repo("src")
    git_server.create_repo("dst")
    git_server.set_ref("src.git", "refs/heads/main", git_server.commit("src.git", "c1"))
    target = admin.setup_job(git_server)
    run = admin.sync_and_wait(target.job_id, timeout=30)
    assert run["status"] == "succeeded", (run, proc.drain())


def test_req_team_03_reset_password_cli(platform: Platform) -> None:
    """REQ-TEAM-03: CLI reset issues a new password that must be changed."""
    with platform.app.state.sessionmaker() as db:
        password = reset_password(db, "admin")
    api = platform.new_api()
    me = api.login("admin", password)
    assert me["user"]["must_change_password"]


def test_req_nfr_04_csrf_and_login_throttle(platform: Platform) -> None:
    api = platform.new_api()
    api.login("admin", "correct horse battery")
    r = api.client.post("/api/v1/admin/zones", json={"name": "z"})
    assert r.status_code == 403 and r.json()["error_code"] == "CSRF_FAILED"
    for _ in range(5):
        api.post("/api/v1/auth/login", {"username": "nobody", "password": "x"}, expect=401)
    api.post("/api/v1/auth/login", {"username": "nobody", "password": "x"}, expect=429)


def test_req_team_01_other_team_is_not_found(platform: Platform, git_server: GitHttpServer) -> None:
    """REQ-TEAM-01: team resources of another team look absent (404); refs across teams 422."""
    p = platform
    setup = register_git_server(p, git_server)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "rules": [{"source_pattern": "refs/heads/*"}],
            "remotes": [
                remote(setup, "s", "source", "a.git"),
                remote(setup, "d", "target", "b.git"),
            ],
        },
        expect=201,
    )["job"]
    p.api.post("/api/v1/admin/teams", {"slug": "beta", "name": "Beta"}, expect=201)
    created = p.api.post("/api/v1/admin/users", {"username": "bob"}, expect=201)
    p.api.put("/api/v1/admin/teams/beta/members", {"username": "bob", "role": "owner"})

    bob = Api(p.new_api().client)
    bob.login("bob", created["initial_password"])
    bob.post(
        "/api/v1/auth/password",
        {"old_password": created["initial_password"], "new_password": "bob's new password"},
        expect=204,
    )
    for path in (f"/jobs/{job['id']}", "/jobs", f"/credentials/{setup.credential_id}", "/runs"):
        bob.get(f"/api/v1/teams/alpha{path}", expect=404)
    bob.post(f"/api/v1/teams/alpha/jobs/{job['id']}/sync", {}, expect=404)
    bob.get(f"/api/v1/teams/beta/jobs/{job['id']}", expect=404)
    bob.get(f"/api/v1/teams/beta/credentials/{setup.credential_id}", expect=404)
    # Using alpha's credential from beta is a cross-team reference: 422.
    r = bob.post(
        "/api/v1/teams/beta/jobs",
        {
            "name": "steal",
            "rules": [{"source_pattern": "refs/heads/*"}],
            "remotes": [
                remote(setup, "s", "source", "a.git"),
                remote(setup, "d", "target", "c.git"),
            ],
        },
    )
    assert r["error_code"] == "VALIDATION_FAILED"
    # Not a platform admin: admin API refused.
    bob.get("/api/v1/admin/teams", expect=403)


def test_req_job_validation(platform: Platform, git_server: GitHttpServer) -> None:
    """REQ-JOB-01/02/03, REQ-RULE-02: invalid configurations are rejected with 422."""
    p = platform
    setup = register_git_server(p, git_server)
    src, dst = remote(setup, "s", "source", "a.git"), remote(setup, "d", "target", "b.git")
    rule = {"source_pattern": "refs/heads/*"}
    cases = [
        {"remotes": [src], "rules": [rule]},  # no target
        {
            "remotes": [src, remote(setup, "d", "target", "/a.git/")],
            "rules": [rule],
        },  # same repo
        {"remotes": [src, dst], "rules": [{"source_pattern": "refs/heads/*/x/*"}]},
        {
            "remotes": [src, dst],
            "rules": [{"source_pattern": "refs/heads/*", "target_pattern": "refs/heads/main"}],
        },
        {
            "remotes": [src, dst],
            "rules": [
                {"source_pattern": "refs/heads/a", "target_pattern": "refs/heads/x"},
                {"source_pattern": "refs/heads/b", "target_pattern": "refs/heads/x"},
            ],
        },
        {"remotes": [src, dst], "rules": [{"source_pattern": "refs/heads/*", "targets": ["s"]}]},
        {"remotes": [src, dst], "rules": []},
    ]
    for case in cases:
        r = p.api.post(p.t("/jobs"), {"name": "bad", **case}, expect=422)
        assert r["error_code"] == "VALIDATION_FAILED", case

    job = p.api.post(
        p.t("/jobs"),
        {"name": "ok", "remotes": [src, dst], "rules": [rule], "enabled": False},
        expect=201,
    )["job"]
    r = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=409)
    assert r["error_code"] == "JOB_DISABLED"
    # A credential used by an enabled job cannot be deleted.
    enabled = p.api.post(
        p.t("/jobs"), {"name": "ok2", "remotes": [src, dst], "rules": [rule]}, expect=201
    )
    assert enabled["job"]["enabled"]
    p.api.call("DELETE", p.t(f"/credentials/{setup.credential_id}"), 422)


def test_req_trg_05_triggers_merge_into_queued_run(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    setup = register_git_server(p, git_server)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "rules": [{"source_pattern": "refs/heads/*"}],
            "remotes": [
                remote(setup, "s", "source", "a.git"),
                remote(setup, "d", "target", "b.git"),
            ],
        },
        expect=201,
    )["job"]
    first = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {"refs": ["refs/heads/a"]}, expect=202)
    second = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {"refs": ["refs/heads/b"]}, expect=202)
    assert not first["merged"] and second["merged"] and first["run_id"] == second["run_id"]
    run = p.api.get(p.t(f"/runs/{first['run_id']}"))
    assert run["scope"] == ["refs/heads/a", "refs/heads/b"] and len(run["triggers"]) == 2
    p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)
    assert p.api.get(p.t(f"/runs/{first['run_id']}"))["scope"] is None
    p.api.post(p.t(f"/runs/{first['run_id']}/cancel"), {}, expect=202)
    assert p.api.get(p.t(f"/runs/{first['run_id']}"))["status"] == "canceled"
