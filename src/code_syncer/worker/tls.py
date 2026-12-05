"""How a Worker trusts the Server (design §12.3, ADR-0015).

Run specs carry credential plaintext, so the Worker-to-Server link must be HTTPS
with a verified certificate. Plain HTTP is only allowed to a loopback address.
"""

from __future__ import annotations

import logging
import re
import ssl
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from code_syncer.config import env_name
from code_syncer.core.net import ConfigError, is_loopback_host

log = logging.getLogger(__name__)

MODE_CA = "ca"
MODE_NONE = "none"
MODE_LOOPBACK_HTTP = "loopback-http"
MODE_BUILTIN_PINNED = "builtin-pinned"
SELECTABLE_MODES = (MODE_CA, MODE_NONE)

INSECURE_ACK_SETTING = "worker.tls.insecure_ack"
INSECURE_ACK_VALUE = "credentials-can-be-intercepted"

_PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


@dataclass(frozen=True)
class TlsSetup:
    verify: ssl.SSLContext | bool
    mode: str  # reported to the Server in heartbeats


def _base_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # Lets a CA file that is the Server's own (self-signed) certificate act as trust anchor.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def worker_tls(
    server_url: str, mode: str, ca_file: str | Path | None, insecure_ack: str | None
) -> TlsSetup:
    """Validate the Server URL and build the verification setup for a standalone Worker."""
    parts = urlsplit(server_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"worker.server_url must be an https:// URL: {server_url!r}")
    if parts.scheme == "http":
        if not is_loopback_host(parts.hostname):
            raise ConfigError(
                "worker.server_url must use https://; plain http:// is only allowed to a loopback "
                "address because run specs carry credentials"
            )
        return TlsSetup(verify=True, mode=MODE_LOOPBACK_HTTP)
    if mode not in SELECTABLE_MODES:
        raise ConfigError(f"worker.tls.verify must be one of {', '.join(SELECTABLE_MODES)}")
    if mode == MODE_NONE:
        if insecure_ack != INSECURE_ACK_VALUE:
            raise ConfigError(
                f"worker.tls.verify=none also requires {INSECURE_ACK_SETTING}: "
                f"{INSECURE_ACK_VALUE} (or {env_name(INSECURE_ACK_SETTING)}): "
                "without verification anyone on the path can read the credentials sent to "
                "this worker"
            )
        log.warning(
            "TLS VERIFICATION IS DISABLED: credentials sent to this worker can be "
            "intercepted. Use only for debugging, never in production."
        )
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return TlsSetup(verify=context, mode=MODE_NONE)
    context = _base_context()
    if ca_file:
        context = ssl.create_default_context(cafile=ca_file)
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return TlsSetup(verify=context, mode=MODE_CA)


def builtin_pinned(cert_chain_pem: str) -> TlsSetup:
    """all-in-one over TLS: trust exactly the Server's own leaf certificate (design §12.2).

    The built-in worker connects to an address of this machine, which the certificate
    need not name, so the hostname is not checked; trusting only the leaf pins the
    connection.
    """
    match = _PEM_CERT.search(cert_chain_pem)
    if match is None:
        raise ConfigError("TLS certificate file contains no PEM certificate")
    # An empty trust store plus the leaf: the system CAs must not be accepted here.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=match.group(0))
    return TlsSetup(verify=context, mode=MODE_BUILTIN_PINNED)
