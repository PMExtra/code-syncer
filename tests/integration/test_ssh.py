"""SSH transport: servers, SSH key credentials and syncing over SSH.

REQ-SRV-01, REQ-SRV-03, ADR-0022, design §4.3, §8.9.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from code_syncer.core import ssh
from tests.integration.conftest import Platform
from tests.integration.git_server import GitHttpServer
from tests.integration.ssh_server import SshServer, running_sshd
from tests.integration.test_inspections import inspect, run

ADMIN = "/api/v1/admin/git-servers"


@pytest.fixture
def sshd(tmp_path: Path) -> Iterator[SshServer]:
    yield from running_sshd(tmp_path / "sshd")


def _zone(p: Platform) -> str:
    return str(p.api.post("/api/v1/admin/zones", {"name": "z"}, expect=201)["id"])


def _server(p: Platform, sshd: SshServer, git: GitHttpServer, **extra: Any) -> Any:
    body = {
        "name": "ssh-git",
        "provider": "generic",
        "ssh_url": sshd.url(git.root) + "/",
        "ssh_known_hosts": sshd.host_key_line,
        "zone_id": _zone(p),
        "default_access": "write",
        **extra,
    }
    return p.api.post(ADMIN, body, expect=201)


def _credential(p: Platform, server_id: str, key: str, expect: int = 201, **extra: Any) -> Any:
    body = {"name": "deploy", "git_server_id": server_id, "kind": "ssh_key", "secret": key}
    return p.api.post(p.t("/credentials"), {**body, **extra}, expect=expect)


def _job(p: Platform, server_id: str, cred_id: str) -> Any:
    def remote(name: str, role: str, repo: str) -> dict[str, Any]:
        return {
            "name": name,
            "role": role,
            "git_server_id": server_id,
            "repo_path": repo,
            "credential_id": cred_id,
        }

    body = {
        "name": "over-ssh",
        "remotes": [remote("source", "source", "src.git"), remote("t1", "target", "t1.git")],
        "rules": [{"source_pattern": "refs/heads/*"}],
    }
    return p.api.post(p.t("/jobs"), body, expect=201)["job"]


def _seed(git: GitHttpServer) -> str:
    for name in ("src", "t1"):
        git.create_repo(name)
    head = git.commit("src.git", "c1")
    git.set_ref("src.git", "refs/heads/main", head)
    return head


def _sync(p: Platform, job_id: str) -> Any:
    run_id = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    return p.api.get(p.t(f"/runs/{run_id}"))


def test_ssh_servers_need_registered_host_keys_req_srv_01(
    platform: Platform, sshd: SshServer, git_server: GitHttpServer
) -> None:
    p = platform
    zone = _zone(p)
    base = {"name": "s", "provider": "generic", "zone_id": zone, "default_access": "write"}
    url = sshd.url(git_server.root)
    p.api.post(ADMIN, {**base, "ssh_url": url}, expect=422)  # no host keys
    bad = p.api.post(ADMIN, {**base, "ssh_url": "git@h:g", "ssh_known_hosts": "x"}, expect=422)
    assert bad["error_code"] == "SSH_URL_INVALID"
    bad = p.api.post(ADMIN, {**base, "ssh_url": url, "ssh_known_hosts": "junk"}, expect=422)
    assert bad["error_code"] == "SSH_KNOWN_HOSTS_INVALID"

    server = p.api.post(
        ADMIN, {**base, "ssh_url": url + "/", "ssh_known_hosts": sshd.host_key_line}, expect=201
    )
    assert server["ssh_url"] == url  # normalised
    blob = ssh.parse_known_hosts(sshd.host_key_line)[0]
    assert server["ssh_host_keys"] == [f"{blob.type} {blob.fingerprint}"]
    # An HTTP(S) credential needs an HTTP(S) address.
    _credential(p, server["id"], "x", expect=422, kind="token")

    # The SSH address cannot go while an SSH key uses it; with none, its keys go too.
    cred = _credential(p, server["id"], sshd.client_key)
    p.api.call("PATCH", f"{ADMIN}/{server['id']}", 422, json={"ssh_url": None})
    p.api.call("DELETE", p.t(f"/credentials/{cred['id']}"), 204)
    out = p.api.call(
        "PATCH", f"{ADMIN}/{server['id']}", 200, json={"ssh_url": "", "http_url": git_server.url}
    )
    assert out["ssh_url"] is None and out["ssh_host_keys"] == []  # blank is none
    # Host keys alone, without an SSH URL, are refused.
    keys = {"ssh_known_hosts": sshd.host_key_line}
    p.api.call("PATCH", f"{ADMIN}/{server['id']}", 422, json=keys)
    # A full known_hosts line must name this server: port 22 output does not.
    other_port = {"ssh_url": url, "ssh_known_hosts": f"127.0.0.1 {sshd.host_key_line}"}
    bad = p.api.call("PATCH", f"{ADMIN}/{server['id']}", 422, json=other_port)
    assert bad["error_code"] == "SSH_KNOWN_HOSTS_INVALID"


def test_ssh_key_credentials_req_srv_03(
    platform: Platform, sshd: SshServer, git_server: GitHttpServer, tmp_path: Path
) -> None:
    p = platform
    http_only = p.api.post(
        ADMIN,
        {
            "name": "http",
            "provider": "gitlab",
            "http_url": git_server.url,
            "zone_id": _zone(p),
            "default_access": "write",
        },
        expect=201,
    )
    _credential(p, http_only["id"], sshd.client_key, expect=422)  # no SSH address
    server = p.api.post(
        ADMIN,
        {
            "name": "both",
            "provider": "gitlab",
            "http_url": git_server.url,
            "ssh_url": sshd.url(git_server.root),
            "ssh_known_hosts": sshd.host_key_line,
            "zone_id": http_only["zone_id"],
            "default_access": "write",
        },
        expect=201,
    )
    encrypted = tmp_path / "enc"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "pw", "-f", str(encrypted)], check=True
    )
    refused = _credential(p, server["id"], encrypted.read_text(), expect=422)
    assert refused["error_code"] == "SSH_KEY_ENCRYPTED"
    assert _credential(p, server["id"], "nope", expect=422)["error_code"] == "SSH_KEY_INVALID"
    # No platform API with an SSH key (ADR-0020, ADR-0022).
    _credential(p, server["id"], sshd.client_key, expect=422, api_enabled=True)
    _credential(p, server["id"], sshd.client_key, expect=422, username="a;b")

    cred = _credential(p, server["id"], sshd.client_key)
    assert cred["ssh_public_key"].split()[:2] == sshd.client_public.split()[:2]
    assert cred["ssh_fingerprint"] == ssh.public_key_fingerprint(cred["ssh_public_key"])
    assert "PRIVATE" not in str(cred)
    # A new key: a new public key and secret version.
    other = p.api.call(
        "PATCH", p.t(f"/credentials/{cred['id']}"), 200, json={"secret": sshd.other_key}
    )
    assert other["ssh_public_key"] != cred["ssh_public_key"]
    p.api.call("PATCH", p.t(f"/credentials/{cred['id']}"), 422, json={"secret": "nope"})


def test_sync_over_ssh_req_srv_03(
    platform: Platform, sshd: SshServer, git_server: GitHttpServer
) -> None:
    p = platform
    head = _seed(git_server)
    server = _server(p, sshd, git_server)
    # A key pasted with CRLF line endings works: it is kept with LF (design §8.9).
    cred = _credential(p, server["id"], sshd.client_key.replace("\n", "\r\n"))
    job = _job(p, server["id"], cred["id"])
    done = _sync(p, job["id"])
    assert done["status"] == "succeeded", done
    assert git_server.refs("t1.git")["refs/heads/main"] == head
    log = p.api.get(p.t(f"/runs/{done['id']}/log"))
    assert "PRIVATE KEY" not in log and sshd.client_key.split("\n")[1] not in log

    # Connection test over SSH: ls-remote only.
    p.agent.client.heartbeat(0)
    task = inspect(p, {"credential_id": cred["id"], "repo_path": "src.git"})
    assert run(p, task["id"])["status"] == "succeeded"
    inspect(p, {"credential_id": cred["id"]}, expect=422)  # nothing to check without a repo


def test_repo_paths_have_one_spelling_req_job_02(
    platform: Platform, sshd: SshServer, git_server: GitHttpServer
) -> None:
    """git decodes ssh:// URLs: encoded or spaced paths are refused (design §4.3)."""
    p = platform
    server = _server(p, sshd, git_server)
    cred = _credential(p, server["id"], sshd.client_key)
    for bad in ("x/%2e%2e/other", "g/my repo", "g/a#b", "g/a?b", "g\\r"):
        body = {
            "name": "bad",
            "remotes": [
                {
                    "name": n,
                    "role": role,
                    "git_server_id": server["id"],
                    "repo_path": path,
                    "credential_id": cred["id"],
                }
                for n, role, path in (("s", "source", bad), ("t", "target", "t1.git"))
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        }
        p.api.post(p.t("/jobs"), body, expect=422)
    # A home path (Bitbucket personal repositories) stays inside the prefix.
    body["remotes"][0]["repo_path"] = "~alice/r.git"  # type: ignore[index]
    p.api.post(p.t("/jobs"), body, expect=201)


def test_ssh_failures_are_classified_req_srv_01(
    platform: Platform, sshd: SshServer, git_server: GitHttpServer
) -> None:
    p = platform
    _seed(git_server)
    # A key the server does not know: AUTH_FAILED.
    server = _server(p, sshd, git_server)
    cred = _credential(p, server["id"], sshd.other_key)
    job = _job(p, server["id"], cred["id"])
    failed = _sync(p, job["id"])
    assert (failed["status"], failed["error_code"]) == ("failed", "AUTH_FAILED"), failed

    # A host key other than the registered one: HOST_KEY_MISMATCH, never trusted.
    wrong = ssh_keygen_pub()
    p.api.call("PATCH", f"{ADMIN}/{server['id']}", 200, json={"ssh_known_hosts": wrong})
    p.api.call("PATCH", p.t(f"/credentials/{cred['id']}"), 200, json={"secret": sshd.client_key})
    mismatch = _sync(p, job["id"])
    assert mismatch["error_code"] == "HOST_KEY_MISMATCH", mismatch


def ssh_keygen_pub() -> str:
    key = ed25519.Ed25519PrivateKey.generate().public_key()
    return key.public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    ).decode()
