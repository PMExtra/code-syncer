"""Server and Worker as separate processes over native TLS (REQ-NFR-01, REQ-NET-04, REQ-CFG-01).

Also covers scale and transfer paths that the in-process tests do not reach:
thousands of matched refs (REQ-NFR-03) and a pack large enough that git switches
to chunked HTTP transfer.
"""

from __future__ import annotations

import ssl
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.integration.git_server import GitHttpServer, make_tls_material
from tests.integration.ports import free_port
from tests.integration.processes import AdminHttp, Proc

BRANCHES = 2000
TAGS = 1000
BLOB_BYTES = 8 * 1024 * 1024  # well above git's 1 MiB http.postBuffer


@pytest.fixture
def server_proc(tmp_path: Path, master_key_env: str, database_url: str) -> Iterator[Proc]:
    tls_dir = tmp_path / "server-tls"
    tls_dir.mkdir()
    ca_pem, cert, key = make_tls_material(tls_dir)
    (tls_dir / "ca.pem").write_text(ca_pem)
    port = free_port()
    url = f"https://127.0.0.1:{port}"
    proc = Proc(
        [
            "server",
            "--data-dir",
            str(tmp_path / "data"),
            "--port",
            str(port),
            "--tls-cert",
            str(cert),
            "--tls-key",
            str(key),
            "--server-url",
            url,
        ],
        {"CODE_SYNCER_MASTER_KEY": master_key_env, "CODE_SYNCER_DATABASE__URL": database_url},
        url=url,
    )
    try:
        yield proc
    finally:
        proc.stop()


def _populate(git: GitHttpServer) -> dict[str, str]:
    git.create_repo("src")
    git.create_repo("dst")
    big = git.commit_with_blob("src.git", "big", BLOB_BYTES)
    tips = [big]
    for i in range(20):
        tips.append(git.commit("src.git", f"c{i}", tips[-1]))
    refs = {f"refs/heads/feature/b{i:04d}": tips[i % len(tips)] for i in range(BRANCHES)}
    refs.update({f"refs/tags/v{i:04d}": tips[i % len(tips)] for i in range(TAGS)})
    refs["refs/heads/main"] = tips[-1]
    git.set_refs("src.git", refs)
    return git.refs("src.git")


def test_split_deployment_over_tls_with_many_refs(
    server_proc: Proc, git_server: GitHttpServer, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    username = server_proc.wait_for(r"username: (\S+)").group(1)
    password = server_proc.wait_for(r"password: (\S+)").group(1)
    server_proc.wait_for(r"Uvicorn running")
    ca_file = tmp_path / "server-tls" / "ca.pem"
    verify = ssl.create_default_context(cafile=str(ca_file))
    admin = AdminHttp.first_login(server_proc.url, username, password, verify=verify)
    request.addfinalizer(admin.close)

    source_refs = _populate(git_server)
    assert len(source_refs) == BRANCHES + TAGS + 1
    target = admin.setup_job(git_server)

    # A standalone worker registered for the zone, configured from YAML + token file.
    created = admin.call(
        "POST", "/api/v1/admin/workers", {"name": "w1", "zone_ids": [target.zone_id]}, 201
    )
    token_file = tmp_path / "worker.token"
    token_file.write_text(created["token"] + "\n")
    config = tmp_path / "worker.yaml"
    config.write_text(
        f"worker:\n  server_url: {server_proc.url}\n  token_file: {token_file}\n"
        f"  cache_dir: {tmp_path / 'worker-cache'}\n  tls:\n    ca_file: {ca_file}\n"
    )
    worker = Proc(["worker", "--config", str(config)], {})
    request.addfinalizer(worker.stop)

    started = time.monotonic()
    run = admin.sync_and_wait(target.job_id, timeout=180)
    first = time.monotonic() - started
    assert run["status"] == "succeeded", (
        run["error_code"],
        run["error_message"],
        worker.drain()[-3000:],
    )
    assert git_server.refs("dst.git") == source_refs
    assert git_server.chunked_requests > 0  # the large pack really went chunked

    workers = {w["name"]: w for w in admin.call("GET", "/api/v1/admin/workers")["items"]}
    assert workers["w1"]["tls_verify"] == "ca"
    assert run["worker_id"] == workers["w1"]["id"]

    started = time.monotonic()
    again = admin.sync_and_wait(target.job_id, timeout=180)
    unchanged = time.monotonic() - started
    assert again["status"] == "succeeded" and not again["has_changes"]
    # Not a benchmark (design §16.3): a loose guard against accidental per-ref blowups.
    print(f"\n{len(source_refs)} refs: first sync {first:.1f}s, unchanged run {unchanged:.1f}s")
    assert unchanged < 60
