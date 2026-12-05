"""Server URL, proxies, native TLS and Worker verification (REQ-NET-01..04, M1 acceptance #8)."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from code_syncer.server.api import auth as auth_api
from code_syncer.server.app import create_app
from code_syncer.server.bootstrap import ensure_builtin_worker, ensure_initial_admin
from code_syncer.server.config import Settings
from code_syncer.server.models import Worker
from code_syncer.server.net import ServerUrl, parse_networks
from code_syncer.worker.client import WorkerClient
from code_syncer.worker.tls import builtin_pinned, worker_tls
from tests.integration.git_server import make_tls_material

PUBLIC = "https://sync.example.com"
PROXY = ("127.0.0.1", 40000)
OUTSIDER = ("203.0.113.9", 40000)
VIA_PROXY = {
    "X-Forwarded-Proto": "https",
    "X-Forwarded-Host": "sync.example.com",
    "X-Forwarded-For": "198.51.100.7",
}


@pytest.fixture
def proxied_app(settings: Settings) -> Iterator[FastAPI]:
    auth_api._failures.clear()
    app = create_app(replace(settings, server_url=ServerUrl.parse(PUBLIC)))
    yield app


def _client(app: FastAPI, peer: tuple[str, int]) -> TestClient:
    return TestClient(app, client=peer, follow_redirects=False)


def test_redirects_to_server_url_req_net_01(proxied_app: FastAPI) -> None:
    with _client(proxied_app, OUTSIDER) as client:
        response = client.get("/api/v1/me?x=1")
        assert response.status_code == 308
        assert response.headers["location"] == f"{PUBLIC}/api/v1/me?x=1"
        # Exempt paths are served as-is (ADR-0014).
        assert client.get("/healthz").status_code == 200
        assert client.post("/worker/v1/heartbeat", json={"version": "x"}).status_code == 426


def test_trusted_proxy_headers_req_net_02(proxied_app: FastAPI) -> None:
    with _client(proxied_app, PROXY) as client:
        response = client.get("/api/v1/me", headers=VIA_PROXY)
        assert response.status_code == 401  # served, not redirected
        assert response.headers["strict-transport-security"] == "max-age=2592000"
        forwarded = {"Forwarded": 'for=198.51.100.7;proto=https;host="sync.example.com"'}
        assert client.get("/api/v1/me", headers=forwarded).status_code == 401
    # The same headers from an untrusted peer are ignored.
    with _client(proxied_app, OUTSIDER) as client:
        response = client.get("/api/v1/me", headers=VIA_PROXY)
        assert response.status_code == 308
        assert "strict-transport-security" not in response.headers


def test_secure_cookie_only_over_https_req_net_03(proxied_app: FastAPI) -> None:
    with proxied_app.state.sessionmaker() as db:
        created = ensure_initial_admin(db)
    assert created is not None
    body = {"username": created[0], "password": created[1]}
    with _client(proxied_app, PROXY) as client:
        response = client.post("/api/v1/auth/login", json=body, headers=VIA_PROXY)
        assert response.status_code == 200
        assert "secure" in response.headers["set-cookie"].lower()


def test_plain_http_cookie_and_no_hsts(settings: Settings) -> None:
    auth_api._failures.clear()
    app = create_app(replace(settings, trusted_proxies=parse_networks("")))
    with app.state.sessionmaker() as db:
        created = ensure_initial_admin(db)
    assert created is not None
    with _client(app, PROXY) as client:
        response = client.post(
            "/api/v1/auth/login",
            json={"username": created[0], "password": created[1]},
            headers=VIA_PROXY,  # proxy not trusted: still plain HTTP
        )
        assert response.status_code == 200
        assert "secure" not in response.headers["set-cookie"].lower()
        assert "strict-transport-security" not in response.headers


# ---- native TLS end to end ------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
def tls_server(
    settings: Settings, tmp_path: Path
) -> Iterator[tuple[str, str, Path, Path, FastAPI]]:
    ca_pem, cert, key = make_tls_material(tmp_path)
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(ca_pem)
    port = _free_port()
    base = f"https://127.0.0.1:{port}"
    app = create_app(
        replace(settings, tls_cert=cert, tls_key=key, server_url=ServerUrl.parse(base))
    )
    with app.state.sessionmaker() as db:
        token = ensure_builtin_worker(db)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
            log_level="warning",
            proxy_headers=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    try:
        yield base, token, ca_file, cert, app
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _tls_mode(app: FastAPI) -> str | None:
    with app.state.sessionmaker() as db:
        mode: str | None = db.scalars(select(Worker.tls_verify).where(Worker.builtin)).one()
        return mode


def test_worker_verifies_native_tls_req_net_04(
    tls_server: tuple[str, str, Path, Path, FastAPI],
) -> None:
    base, token, ca_file, cert, app = tls_server
    tls = worker_tls(base, "ca", str(ca_file), None)
    client = WorkerClient(base, token, verify=tls.verify, tls_mode=tls.mode)
    try:
        client.heartbeat(0)
    finally:
        client.close()
    assert _tls_mode(app) == "ca"

    # all-in-one built-in worker: pins the Server's own leaf certificate.
    pinned = builtin_pinned(cert.read_text())
    client = WorkerClient(base, token, verify=pinned.verify, tls_mode=pinned.mode)
    try:
        client.heartbeat(0)
    finally:
        client.close()
    assert _tls_mode(app) == "builtin-pinned"

    # The system trust store does not know the test CA.
    client = WorkerClient(base, token, tls_mode="ca")
    try:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            client.heartbeat(0)
    finally:
        client.close()

    # HSTS over native TLS; the matching SERVER_URL means no redirect.
    with httpx.Client(verify=tls.verify) as http:
        response = http.get(f"{base}/api/v1/me")
        assert response.status_code == 401
        assert response.headers["strict-transport-security"] == "max-age=2592000"
