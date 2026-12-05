"""Server address, proxy headers and start-up checks (REQ-NET-01..03, ADR-0014)."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_syncer.core.net import ConfigError, is_loopback_host
from code_syncer.server.net import (
    DEFAULT_TRUSTED_PROXIES,
    ServerUrl,
    check_network_config,
    parse_host_header,
    parse_networks,
    resolve_origin,
)

TRUSTED = list(DEFAULT_TRUSTED_PROXIES)


def test_server_url_parse_req_net_01() -> None:
    url = ServerUrl.parse("https://Sync.Example.com/")
    assert (url.scheme, url.host, url.port, url.origin) == (
        "https",
        "sync.example.com",
        443,
        "https://sync.example.com",
    )
    assert ServerUrl.parse("http://[::1]:8080").origin == "http://[::1]:8080"
    for bad in ("ftp://x", "https://u:p@x", "https://x/sub", "https://x?a=1", "x.example"):
        with pytest.raises(ConfigError):
            ServerUrl.parse(bad)


def test_parse_host_header() -> None:
    assert parse_host_header("example.com", "https") == ("example.com", 443)
    assert parse_host_header("Example.com:8443", "https") == ("example.com", 8443)
    assert parse_host_header("[::1]:80", "http") == ("::1", 80)
    assert parse_host_header("bad host", "http") is None


def test_loopback_and_networks() -> None:
    assert is_loopback_host("localhost") and is_loopback_host("::1")
    assert is_loopback_host("127.0.0.5") and not is_loopback_host("10.0.0.1")
    assert parse_networks("10.0.0.0/8, ::1") == parse_networks("10.0.0.0/8,::1/128")
    with pytest.raises(ConfigError):
        parse_networks("not-an-ip")


def test_untrusted_peer_headers_ignored_req_net_02() -> None:
    origin = resolve_origin(
        "203.0.113.9", {"x-forwarded-proto": "https", "x-forwarded-for": "1.1.1.1"}, TRUSTED
    )
    assert (origin.client, origin.scheme, origin.host) == ("203.0.113.9", None, None)


def test_forwarded_header_preferred_and_spoofed_hops_skipped_req_net_02() -> None:
    headers = {
        "forwarded": 'for=6.6.6.6;proto=http, for="198.51.100.7:4711";proto=https;host=a.example',
        "x-forwarded-proto": "http",
    }
    trusted = [*TRUSTED, *parse_networks("10.0.0.0/8")]
    origin = resolve_origin("127.0.0.1", headers, trusted)
    assert (origin.client, origin.scheme, origin.host) == ("198.51.100.7", "https", "a.example")


def test_x_forwarded_chain_walks_trusted_hops_req_net_02() -> None:
    trusted = [*TRUSTED, *parse_networks("10.0.0.0/8")]
    headers = {
        "x-forwarded-for": "6.6.6.6, 198.51.100.7, 10.0.0.2",
        "x-forwarded-proto": "http, https, https",
    }
    origin = resolve_origin("127.0.0.1", headers, trusted)
    assert (origin.client, origin.scheme) == ("198.51.100.7", "https")


def _check(tmp_path: Path | None = None, **kw: object) -> list[str]:
    args: dict[str, object] = {
        "bind_host": "127.0.0.1",
        "server_url": None,
        "tls_cert": None,
        "tls_key": None,
        "trusted_proxies": TRUSTED,
        "hsts_max_age": 0,
    }
    args.update(kw)
    return check_network_config(**args)  # type: ignore[arg-type]


def test_startup_checks_req_net_01(tls_files: tuple[Path, Path]) -> None:
    cert, key = tls_files
    assert _check() == []
    assert len(_check(bind_host="0.0.0.0")) == 1  # noqa: S104 - warn, do not refuse
    assert _check(bind_host="0.0.0.0", server_url=ServerUrl.parse("https://a.example")) == []  # noqa: S104
    assert _check(bind_host="0.0.0.0", tls_cert=cert, tls_key=key) == []  # noqa: S104
    with pytest.raises(ConfigError, match="set together"):
        _check(tls_cert=cert)
    with pytest.raises(ConfigError, match="http://"):
        _check(tls_cert=cert, tls_key=key, server_url=ServerUrl.parse("http://a.example"))
    with pytest.raises(ConfigError, match="loop"):
        _check(server_url=ServerUrl.parse("https://a.example"), trusted_proxies=[])
    with pytest.raises(ConfigError, match="cannot load"):
        _check(tls_cert=key, tls_key=key)
    with pytest.raises(ConfigError, match="negative"):
        _check(hsts_max_age=-1)


@pytest.fixture
def tls_files(tmp_path: Path) -> tuple[Path, Path]:
    from tests.integration.git_server import make_tls_material

    _, cert, key = make_tls_material(tmp_path)
    return cert, key


def test_builtin_worker_dials_an_address_the_server_listens_on() -> None:
    from code_syncer.cli import _builtin_worker_host

    assert _builtin_worker_host("0.0.0.0") == "127.0.0.1"  # noqa: S104
    assert _builtin_worker_host("::") == "[::1]"
    assert _builtin_worker_host("127.0.0.1") == "127.0.0.1"
    assert _builtin_worker_host("localhost") == "localhost"
    assert _builtin_worker_host("192.168.1.10") == "192.168.1.10"
    assert _builtin_worker_host("fd00::10") == "[fd00::10]"


def test_login_failure_tracking_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from code_syncer.server.api import auth

    monkeypatch.setattr(auth, "_failures", {})
    monkeypatch.setattr(auth, "_last_sweep", 0.0)
    monkeypatch.setattr(auth, "MAX_TRACKED_KEYS", 3)
    key = auth._throttle_key
    assert key("Admin") == key("admin") and len(key("x" * 1_000_000)) == 32
    assert not auth._throttled(key("never-failed"))
    assert auth._failures == {}  # checking alone records nothing

    for _ in range(auth.MAX_FAILURES + 2):
        auth._record_failure(key("admin"))
    assert auth._throttled(key("admin"))
    assert len(auth._failures[key("admin")]) == auth.MAX_FAILURES

    # A flood of other usernames must not lift the lockout: nothing live is evicted,
    # and accounts that no longer fit are refused rather than left unprotected.
    for i in range(10):
        auth._record_failure(key(f"user{i}"))
    assert len(auth._failures) == 3
    assert auth._throttled(key("admin"))
    assert auth._throttled(key("someone-else"))
