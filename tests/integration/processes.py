"""Helpers for tests that run code-syncer as real processes (``python -m code_syncer``)."""

from __future__ import annotations

import os
import queue
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from tests.integration.conftest import TOKEN
from tests.integration.git_server import GitHttpServer


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Proc:
    """A code-syncer subcommand with its combined output pumped into a queue."""

    def __init__(self, args: list[str], env: dict[str, str], url: str = "") -> None:
        self.url = url
        self.lines: queue.Queue[str] = queue.Queue()
        self.output: list[str] = []
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "code_syncer", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env={**os.environ, **env},
            # Windows: its own group, so that Ctrl+Break reaches it alone (interrupt()).
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)

    def wait_for(self, pattern: str, timeout: float = 30) -> re.Match[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.lines.get(timeout=0.2)
            except queue.Empty:
                continue
            self.output.append(line)
            match = re.search(pattern, line)
            if match:
                return match
        raise AssertionError(f"{pattern!r} not printed; output:\n{''.join(self.output)}")

    def drain(self) -> str:
        """Everything printed so far (for assertion messages)."""
        while not self.lines.empty():
            self.output.append(self.lines.get_nowait())
        return "".join(self.output)

    def interrupt(self) -> None:
        """Ask the service to stop as its service manager would: SIGTERM on POSIX,
        Ctrl+Break on Windows, where SIGTERM would end the process outright (ADR-0026)."""
        if sys.platform == "win32":
            self.proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            self.proc.send_signal(signal.SIGTERM)

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stdout is not None:
            self.proc.stdout.close()


@dataclass
class AdminHttp:
    """Logged-in platform admin talking to a running Server over real HTTP(S)."""

    http: httpx.Client
    username: str
    csrf: dict[str, str] = field(default_factory=dict)

    @classmethod
    def first_login(
        cls, base_url: str, username: str, password: str, verify: ssl.SSLContext | bool = True
    ) -> AdminHttp:
        http = httpx.Client(base_url=base_url, timeout=10, verify=verify)
        me = http.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert me.status_code == 200, me.text
        admin = cls(http, username, {"X-CSRF-Token": me.json()["csrf_token"]})
        assert me.json()["user"]["must_change_password"]
        admin.call(
            "POST",
            "/api/v1/auth/password",
            {"old_password": password, "new_password": "a much better password"},
            204,
        )
        return admin

    def call(self, method: str, path: str, body: object = None, expect: int = 200) -> Any:
        r = self.http.request(method, path, json=body, headers=self.csrf)
        assert r.status_code == expect, r.text
        return r.json() if r.content else {}

    def close(self) -> None:
        self.http.close()

    def setup_job(self, git: GitHttpServer, *, src: str = "src", dst: str = "dst") -> SyncTarget:
        """Team, zone, git server, credential and a one-source one-target job."""
        self.call("POST", "/api/v1/admin/teams", {"slug": "alpha", "name": "Alpha"}, 201)
        self.call(
            "PUT", "/api/v1/admin/teams/alpha/members", {"username": self.username, "role": "owner"}
        )
        zone = self.call("POST", "/api/v1/admin/zones", {"name": "internal"}, 201)
        server = self.call(
            "POST",
            "/api/v1/admin/git-servers",
            {
                "name": "git",
                "provider": "generic",
                "http_url": git.url,
                "zone_id": zone["id"],
                "ca_bundle": git.ca_pem,
                "default_access": "write",
            },
            201,
        )
        cred = self.call(
            "POST",
            "/api/v1/teams/alpha/credentials",
            {"name": "tok", "git_server_id": server["id"], "username": "syncer", "secret": TOKEN},
            201,
        )
        access = {"git_server_id": server["id"], "credential_id": cred["id"]}
        job = self.call(
            "POST",
            "/api/v1/teams/alpha/jobs",
            {
                "name": "j",
                "rules": [{"source_pattern": "refs/heads/*"}, {"source_pattern": "refs/tags/*"}],
                "remotes": [
                    {**access, "name": "s", "role": "source", "repo_path": f"{src}.git"},
                    {**access, "name": "d", "role": "target", "repo_path": f"{dst}.git"},
                ],
            },
            201,
        )
        return SyncTarget(zone_id=zone["id"], job_id=job["job"]["id"])

    def sync_and_wait(self, job_id: str, timeout: float = 60) -> dict[str, Any]:
        run_id = self.call("POST", f"/api/v1/teams/alpha/jobs/{job_id}/sync", {}, 202)["run_id"]
        deadline = time.monotonic() + timeout
        run: dict[str, Any] = {"status": "queued"}
        while time.monotonic() < deadline and run["status"] in ("queued", "running"):
            time.sleep(0.3)
            run = self.call("GET", f"/api/v1/teams/alpha/runs/{run_id}")
        return run


@dataclass
class SyncTarget:
    zone_id: str
    job_id: str
