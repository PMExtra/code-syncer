"""Worker-side Server verification (REQ-NET-04, ADR-0015)."""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest

from code_syncer.core.net import ConfigError
from code_syncer.worker.tls import (
    INSECURE_ACK_SETTING,
    INSECURE_ACK_VALUE,
    builtin_pinned,
    worker_tls,
)
from tests.integration.git_server import make_tls_material


def test_plain_http_only_to_loopback_req_net_04() -> None:
    assert worker_tls("http://127.0.0.1:8080", "ca", None, None).mode == "loopback-http"
    assert worker_tls("http://localhost:8080", "ca", None, None).mode == "loopback-http"
    assert worker_tls("http://[::1]:8080", "ca", None, None).mode == "loopback-http"
    with pytest.raises(ConfigError, match="https"):
        worker_tls("http://sync.example.com", "ca", None, None)
    with pytest.raises(ConfigError):
        worker_tls("sync.example.com", "ca", None, None)


def test_ca_mode_req_net_04(tmp_path: Path) -> None:
    setup = worker_tls("https://sync.example.com", "ca", None, None)
    assert setup.mode == "ca"
    assert isinstance(setup.verify, ssl.SSLContext)
    assert setup.verify.verify_mode == ssl.CERT_REQUIRED and setup.verify.check_hostname
    ca_pem, _, _ = make_tls_material(tmp_path)
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(ca_pem)
    pinned = worker_tls("https://sync.example.com", "ca", str(ca_file), None)
    assert isinstance(pinned.verify, ssl.SSLContext)
    assert len(pinned.verify.get_ca_certs()) == 1  # only the given file, not the system store


def test_none_mode_needs_ack_req_net_04() -> None:
    with pytest.raises(ConfigError, match=INSECURE_ACK_SETTING):
        worker_tls("https://sync.example.com", "none", None, None)
    with pytest.raises(ConfigError):
        worker_tls("https://sync.example.com", "none", None, "yes")
    setup = worker_tls("https://sync.example.com", "none", None, INSECURE_ACK_VALUE)
    assert setup.mode == "none"
    assert isinstance(setup.verify, ssl.SSLContext)
    assert setup.verify.verify_mode == ssl.CERT_NONE
    with pytest.raises(ConfigError, match=r"worker\.tls\.verify"):
        worker_tls("https://sync.example.com", "private-ca", None, None)


def test_builtin_pinned_requires_pem() -> None:
    with pytest.raises(ConfigError):
        builtin_pinned("not a certificate")


def test_builtin_pinned_trusts_only_the_given_leaf(tmp_path: Path) -> None:
    """Design §12.2: the system trust store must not be accepted by the built-in worker."""
    ca_pem, _, _ = make_tls_material(tmp_path)
    setup = builtin_pinned(ca_pem)
    assert isinstance(setup.verify, ssl.SSLContext)
    assert setup.verify.verify_mode == ssl.CERT_REQUIRED
    assert setup.verify.cert_store_stats()["x509"] == 1
