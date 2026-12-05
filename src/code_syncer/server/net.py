"""Server address, reverse proxies, canonical redirects and HSTS (design §12.1, ADR-0014)."""

from __future__ import annotations

import ipaddress
import logging
import re
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from code_syncer.core.net import ConfigError, is_loopback_host

__all__ = ["ConfigError", "is_loopback_host"]

log = logging.getLogger(__name__)

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
DEFAULT_TRUSTED_PROXIES: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("127.0.0.1/32"),
    ipaddress.ip_network("::1/128"),
)
DEFAULT_PORTS = {"http": 80, "https": 443}
# Never redirected: workers use an explicit URL, health checks use internal
# addresses, and webhook senders usually do not follow redirects.
REDIRECT_EXEMPT_PREFIXES = ("/worker/", "/healthz", "/hooks/")


@dataclass(frozen=True)
class ServerUrl:
    scheme: str
    host: str  # lower-case; IPv6 without brackets
    port: int

    @property
    def netloc(self) -> str:
        return format_netloc(self.scheme, self.host, self.port)

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.netloc}"

    @classmethod
    def parse(cls, url: str) -> ServerUrl:
        parts = urlsplit(url.strip())
        if parts.scheme not in DEFAULT_PORTS or not parts.hostname:
            raise ConfigError(f"SERVER_URL must be an http:// or https:// URL: {url!r}")
        if parts.username or parts.password:
            raise ConfigError("SERVER_URL must not contain credentials")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ConfigError("SERVER_URL must not contain a path, query or fragment")
        try:
            port = parts.port or DEFAULT_PORTS[parts.scheme]
        except ValueError as exc:
            raise ConfigError(f"invalid port in SERVER_URL: {url!r}") from exc
        return cls(parts.scheme, parts.hostname.lower(), port)


def format_netloc(scheme: str, host: str, port: int) -> str:
    shown = f"[{host}]" if ":" in host else host
    return shown if DEFAULT_PORTS.get(scheme) == port else f"{shown}:{port}"


def parse_host_header(value: str, scheme: str) -> tuple[str, int] | None:
    """Split a Host header into (host, port); None if malformed."""
    match = re.fullmatch(r"\s*(\[[0-9A-Fa-f:.]+\]|[^\s:\[\]]+)(?::(\d{1,5}))?\s*", value)
    if match is None:
        return None
    host = match.group(1).strip("[]").lower()
    port = int(match.group(2)) if match.group(2) else DEFAULT_PORTS.get(scheme, 80)
    return host, port


def parse_networks(value: str) -> list[IPNetwork]:
    networks = []
    for item in (v.strip() for v in value.split(",")):
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ConfigError(f"invalid trusted proxy address or network: {item!r}") from exc
    return networks


def is_trusted(address: str | None, networks: Sequence[IPNetwork]) -> bool:
    if not address:
        return False
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return False
    return any(ip in net for net in networks)


def check_network_config(
    *,
    bind_host: str,
    server_url: ServerUrl | None,
    tls_cert: Path | None,
    tls_key: Path | None,
    trusted_proxies: Sequence[IPNetwork],
    hsts_max_age: int,
) -> list[str]:
    """Raise ConfigError for impossible combinations; return warnings (design §12.1)."""
    if (tls_cert is None) != (tls_key is None):
        raise ConfigError("server.tls.cert and server.tls.key must be set together")
    if hsts_max_age < 0:
        raise ConfigError("server.hsts_max_age must not be negative")
    native_tls = tls_cert is not None and tls_key is not None
    if tls_cert is not None and tls_key is not None:
        try:
            ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(tls_cert, tls_key)
        except (OSError, ssl.SSLError) as exc:
            raise ConfigError(f"cannot load TLS certificate or key: {exc}") from exc
        if server_url is not None and server_url.scheme == "http":
            raise ConfigError(
                "SERVER_URL is http:// but native TLS is enabled: every request would be "
                "redirected to plain HTTP"
            )
    elif server_url is not None and server_url.scheme == "https" and not trusted_proxies:
        raise ConfigError(
            "SERVER_URL is https:// but native TLS is off and no proxy is trusted: requests can "
            "never match SERVER_URL and would be redirected in a loop"
        )
    warnings = []
    https_url = server_url is not None and server_url.scheme == "https"
    if not is_loopback_host(bind_host) and not native_tls and not https_url:
        warnings.append(
            f"listening on {bind_host} without native TLS and without an https:// SERVER_URL: "
            "passwords and session cookies travel in plain text"
        )
    return warnings


# ---- ASGI middleware ------------------------------------------------------


def _forwarded_elements(value: str) -> list[dict[str, str]]:
    """Parse RFC 7239 ``Forwarded`` into one dict per hop."""
    elements = []
    for element in value.split(","):
        pairs: dict[str, str] = {}
        for pair in element.split(";"):
            key, sep, val = pair.strip().partition("=")
            if sep:
                pairs[key.strip().lower()] = val.strip().strip('"')
        elements.append(pairs)
    return elements


def _strip_port(node: str) -> str:
    """``for`` values: ``1.2.3.4``, ``1.2.3.4:80``, ``[::1]``, ``[::1]:80``."""
    if node.startswith("["):
        return node[1 : node.find("]")] if "]" in node else node
    return node.split(":")[0] if node.count(":") == 1 else node


def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in value.split(",")] if value else []


@dataclass(frozen=True)
class Origin:
    client: str | None
    scheme: str | None
    host: str | None


def resolve_origin(
    peer: str | None, headers: Mapping[str, str], trusted: Sequence[IPNetwork]
) -> Origin:
    """Client address, scheme and host as the outermost trusted proxy saw them."""
    if not is_trusted(peer, trusted):
        return Origin(peer, None, None)
    if "forwarded" in headers:
        hops = _forwarded_elements(headers["forwarded"])
        index = len(hops) - 1
        while index > 0 and is_trusted(_strip_port(hops[index].get("for", "")), trusted):
            index -= 1
        hop = hops[index]
        client = _strip_port(hop["for"]) if "for" in hop else peer
        return Origin(client, hop.get("proto"), hop.get("host"))
    chain = _csv(headers.get("x-forwarded-for"))
    if not chain:
        return Origin(
            peer, _last(headers.get("x-forwarded-proto")), _last(headers.get("x-forwarded-host"))
        )
    index = len(chain) - 1
    while index > 0 and is_trusted(chain[index], trusted):
        index -= 1
    hops_from_right = len(chain) - index
    return Origin(
        chain[index],
        _pick(headers.get("x-forwarded-proto"), hops_from_right),
        _pick(headers.get("x-forwarded-host"), hops_from_right),
    )


def _last(value: str | None) -> str | None:
    values = _csv(value)
    return values[-1] if values else None


def _pick(value: str | None, hops_from_right: int) -> str | None:
    """Value written by the same hop as the chosen client address."""
    values = _csv(value)
    if not values:
        return None
    return values[-hops_from_right] if len(values) >= hops_from_right else values[0]


class ProxyHeadersMiddleware:
    """Rewrite scheme, host and client from trusted forwarding headers."""

    def __init__(self, app: ASGIApp, trusted: Sequence[IPNetwork]) -> None:
        self.app = app
        self.trusted = list(trusted)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            peer = scope["client"][0] if scope.get("client") else None
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]
            }
            origin = resolve_origin(peer, headers, self.trusted)
            if origin.scheme is not None or origin.host is not None or origin.client != peer:
                scope = dict(scope)
                if origin.scheme in ("http", "https"):
                    scope["scheme"] = origin.scheme
                if origin.host and parse_host_header(origin.host, scope["scheme"]):
                    scope["headers"] = [
                        (k, v) for k, v in scope["headers"] if k.lower() != b"host"
                    ] + [(b"host", origin.host.encode("latin-1"))]
                if origin.client:
                    scope["client"] = (origin.client, 0)
        await self.app(scope, receive, send)


class CanonicalRedirectMiddleware:
    """308 to SERVER_URL on scheme/host mismatch; HSTS on HTTPS (design §12.1)."""

    def __init__(self, app: ASGIApp, server_url: ServerUrl | None, hsts_max_age: int) -> None:
        self.app = app
        self.server_url = server_url
        self.hsts = f"max-age={hsts_max_age}".encode() if hsts_max_age > 0 else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scheme: str = scope["scheme"]
        if self.server_url is not None and not scope["path"].startswith(REDIRECT_EXEMPT_PREFIXES):
            host = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"host"), "")
            parsed = parse_host_header(host, scheme)
            target = self.server_url
            if parsed is None or (scheme, parsed[0], parsed[1]) != (
                target.scheme,
                target.host,
                target.port,
            ):
                location = target.origin + scope.get("raw_path", scope["path"].encode()).decode(
                    "latin-1"
                )
                if scope.get("query_string"):
                    location += "?" + scope["query_string"].decode("latin-1")
                headers = [(b"location", location.encode("latin-1")), (b"content-length", b"0")]
                if scheme == "https" and self.hsts:
                    headers.append((b"strict-transport-security", self.hsts))
                await send({"type": "http.response.start", "status": 308, "headers": headers})
                await send({"type": "http.response.body", "body": b""})
                return
        if scheme != "https" or self.hsts is None:
            await self.app(scope, receive, send)
            return
        hsts = self.hsts

        async def send_with_hsts(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = dict(message)
                message["headers"] = [
                    *message.get("headers", []),
                    (b"strict-transport-security", hsts),
                ]
            await send(message)

        await self.app(scope, receive, send_with_hsts)
