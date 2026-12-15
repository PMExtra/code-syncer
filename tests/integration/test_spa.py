"""Serving the built Web interface (REQ-UI-01, design §15.1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from code_syncer.server.app import create_app
from code_syncer.server.config import Settings

INDEX = "<!doctype html><div id=app></div>"


@pytest.fixture
def built(tmp_path: Path) -> Path:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text(INDEX)
    (static / "assets" / "index-3f2a1b.js").write_text("console.log(1)")
    return static


def test_req_ui_01_interface_routes_get_the_page(settings: Settings, built: Path) -> None:
    with TestClient(create_app(settings, static_dir=built)) as client:
        for path in ("/", "/login", "/t/alpha/runs/abc", "/t/alpha/jobs/x?y=1"):
            r = client.get(path)
            assert r.status_code == 200 and r.text == INDEX, path
            assert r.headers["content-type"].startswith("text/html")
            assert r.headers["cache-control"] == "no-cache"
            csp = r.headers["content-security-policy"]
            assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp

        assert client.head("/t/alpha").status_code == 200  # monitors probe with HEAD

        asset = client.get("/assets/index-3f2a1b.js")
        assert asset.status_code == 200 and asset.text == "console.log(1)"
        assert "immutable" in asset.headers["cache-control"]
        assert client.get("/assets/missing.js").status_code == 404


def test_req_ui_01_api_and_protocol_paths_are_never_the_page(
    settings: Settings, built: Path
) -> None:
    with TestClient(create_app(settings, static_dir=built)) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        for path in ("/api/v1/nope", "/api", "/worker/v1/nope", "/hooks/x", "/healthz/x"):
            r = client.get(path)
            assert r.status_code in (401, 404), path
            assert r.json()["error_code"] in ("NOT_FOUND", "UNAUTHENTICATED"), path
        assert client.get("/api/v1/me").json()["error_code"] == "UNAUTHENTICATED"
        assert client.post("/t/alpha").status_code == 405  # the page is GET only


def test_built_files_are_compressed_the_rest_is_not_req_ui_01(
    settings: Settings, built: Path
) -> None:
    """Design §15.1: gzip for the built files only, never for the API (BREACH)."""
    script = "console.log('a fairly long line of built code');\n" * 100
    (built / "assets" / "chunk-9a8b7c.js").write_text(script)
    gzip = {"Accept-Encoding": "gzip"}
    with TestClient(create_app(settings, static_dir=built)) as client:
        big = client.get("/assets/chunk-9a8b7c.js", headers=gzip)
        assert big.status_code == 200 and big.text == script  # decoded by the client
        assert big.headers["content-encoding"] == "gzip"
        assert "accept-encoding" in big.headers["vary"].lower()  # for caches on the way
        assert int(big.headers["content-length"]) < len(script) // 10
        assert "immutable" in big.headers["cache-control"]
        assert big.headers["x-content-type-options"] == "nosniff"
        # Over 64 KiB a file is sent in chunks, each compressed on its way.
        large_script = "".join(f"console.log({i});\n" for i in range(20000))
        (built / "assets" / "vendor-1d2e3f.js").write_text(large_script)
        large = client.get("/assets/vendor-1d2e3f.js", headers=gzip)
        assert large.headers["content-encoding"] == "gzip" and large.text == large_script
        small = client.get("/assets/index-3f2a1b.js", headers=gzip)
        assert "content-encoding" not in small.headers
        plain = client.get("/assets/chunk-9a8b7c.js", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers and plain.text == script
        for path in ("/", "/api/v1/me", "/healthz"):
            assert "content-encoding" not in client.get(path, headers=gzip).headers, path


def test_without_a_build_there_is_no_page(settings: Settings, tmp_path: Path) -> None:
    with TestClient(create_app(settings, static_dir=tmp_path / "none")) as client:
        assert client.get("/").status_code == 404
        assert client.get("/healthz").status_code == 200


def test_assets_stay_inside_their_directory_req_ui_01_req_nfr_01(
    settings: Settings, built: Path
) -> None:
    """Windows also separates paths with a backslash and has drive letters: neither
    reaches a file outside ``assets`` (encoded or not)."""
    (built / "secret.txt").write_text("secret")
    outside = built.parent / "outside.txt"
    outside.write_text("outside")
    with TestClient(create_app(settings, static_dir=built)) as client:
        # httpx itself folds a literal "/assets/../x" into "/x", so only forms it sends
        # as they are reach the server; Starlette's StaticFiles does the checking.
        for path in (
            "/assets/%2e%2e/secret.txt",
            "/assets/..%5csecret.txt",
            "/assets/..%5C..%5Coutside.txt",
            "/assets/..\\secret.txt",
            f"/assets/{outside.as_posix()}",
            f"/assets/{outside}",
            "/assets/C:%5cWindows%5cwin.ini",
        ):
            r = client.get(path)
            assert r.text not in ("secret", "outside"), path
            assert r.status_code == 404 or r.text == INDEX, path
