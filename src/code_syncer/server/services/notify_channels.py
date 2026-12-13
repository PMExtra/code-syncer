"""Notification channels: kinds, events, address checks and stored config.

Design §13.3, ADR-0021. A channel's URL may carry a key (e.g. WeCom's ``key=``), so
URL and signing secret are kept encrypted; only a hint with scheme, host and port is
shown back.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
import idna
from sqlalchemy.orm import Session

from code_syncer.server.errors import unprocessable
from code_syncer.server.models import NotifyChannel, PlatformSetting

if TYPE_CHECKING:
    from code_syncer.server.security import Vault

KINDS = ("webhook", "wecom", "dingtalk", "feishu")
# Kinds that sign with a secret of their own; WeCom keeps its key in the URL.
SIGNED_KINDS = frozenset({"webhook", "dingtalk", "feishu"})
# Team events of design §13.1.
TEAM_EVENTS = (
    "run_failed",
    "run_recovered",
    "ref_force_updated",
    "ref_deleted",
    "credential_invalid",
    "credential_expiring",
)
# Events of the platform, for platform channels only (design §10.5, §13.3).
PLATFORM_EVENTS = (
    "worker_offline",
    "worker_recovered",
    "worker_incompatible",
    "no_available_worker",
)
# Events of no job: team-wide subscriptions only (design §13.3).
CREDENTIAL_EVENTS = frozenset({"credential_invalid", "credential_expiring"})
ALLOWED_HOSTS_KEY = "notify.allowed_hosts"


@dataclass(frozen=True)
class ChannelConfig:
    url: str
    secret: str | None = None


# ---- the platform allowlist (ADR-0021) -------------------------------------


def allowed_hosts(db: Session) -> list[str]:
    row = db.get(PlatformSetting, ALLOWED_HOSTS_KEY)
    return list(row.value) if row is not None and isinstance(row.value, list) else []


_HOST = re.compile(r"[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*")


def _ascii_host(host: str) -> str | None:
    """The IDNA (ASCII) form of a host name, as connected to; None if not a host name.

    Encoded with the ``idna`` package (IDNA 2008) exactly as httpx does, so that a
    pattern and a URL agree on the host, and httpx takes whatever passes here.
    """
    value = host.strip().rstrip(".")
    try:
        if not value.isascii():
            value = idna.encode(value.lower()).decode("ascii")
        value = value.lower()
        for label in value.split("."):
            if label.startswith("xn--"):
                idna.decode(label)  # rejects broken labels such as "xn--"
    except idna.IDNAError, UnicodeError:
        return None
    return value if _HOST.fullmatch(value) else None


def normalize_host_pattern(pattern: str) -> str:
    value = pattern.strip()
    wildcard = value.startswith("*.")
    host = _ascii_host(value.removeprefix("*.")) if value.removeprefix("*.") else None
    if host is None:
        raise unprocessable(f"not a host name or *.domain pattern: {pattern!r}")
    return f"*.{host}" if wildcard else host


def host_allowed(host: str, patterns: list[str]) -> bool:
    """Empty means unrestricted; ``*.example.com`` matches subdomains only."""
    if not patterns:
        return True
    host = host.lower().rstrip(".")
    for pattern in patterns:
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]):
                return True
        elif host == pattern:
            return True
    return False


# ---- addresses ----------------------------------------------------------------


def _host_of(url: httpx.URL) -> str | None:
    """The host as the HTTP client connects to it: IDNA form, IPv6 in brackets."""
    raw = url.raw_host.decode("ascii", errors="replace")
    if ":" in raw:  # an IPv6 literal
        return f"[{raw.lower()}]" if re.fullmatch(r"[0-9a-fA-F:.]+", raw) else None
    return _ascii_host(raw) if raw else None


def _parse(url: str) -> tuple[httpx.URL, str]:
    try:
        parsed = httpx.URL(url)
        port = parsed.port
    except (httpx.InvalidURL, ValueError, UnicodeError) as exc:
        raise unprocessable("not a valid notification URL") from exc
    host = _host_of(parsed)
    if parsed.scheme not in ("http", "https") or host is None:
        raise unprocessable("a notification URL must be http or https with a host")
    if port is not None and not 0 < port < 65536:
        raise unprocessable("the port of a notification URL must be 1-65535")
    return parsed, host


def check_url(db: Session, url: str) -> str:
    """The URL if a channel may send there now; 422 otherwise (ADR-0021).

    Parsed as the HTTP client parses it, so the host checked is the one connected to.
    """
    url = url.strip()
    _, host = _parse(url)
    if not host_allowed(host, allowed_hosts(db)):
        raise unprocessable(f"host {host} is not allowed for notifications")
    return url


def url_hint(url: str) -> str:
    """Scheme, host and port only: the path, query and user info may hold keys.

    Feishu robots, for one, carry their token in the path (design §13.3).
    """
    parsed, host = _parse(url)
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    path = "/…" if parsed.path.strip("/") else ""
    return f"{parsed.scheme}://{netloc}{path}"[:500]


# ---- stored config ---------------------------------------------------------------


def _aad(channel: NotifyChannel) -> str:
    return f"notify-channel:{channel.id}"


def store_config(channel: NotifyChannel, config: ChannelConfig, vault: Vault) -> None:
    plain = json.dumps({"url": config.url, "secret": config.secret})
    channel.config_ciphertext, channel.key_version = vault.encrypt(plain, _aad(channel))
    channel.url_hint = url_hint(config.url)
    channel.has_secret = bool(config.secret)


def read_config(channel: NotifyChannel, vault: Vault) -> ChannelConfig:
    data = json.loads(vault.decrypt(channel.config_ciphertext, channel.key_version, _aad(channel)))
    return ChannelConfig(url=data["url"], secret=data.get("secret"))
