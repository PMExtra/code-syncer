"""Server runtime settings, built from the deployment configuration (design §17)."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from pathlib import Path

from code_syncer.config import (
    DEFAULT_HSTS_MAX_AGE,
    Config,
    NotificationsSection,
    RetentionSection,
    read_secret,
)
from code_syncer.server.net import (
    DEFAULT_TRUSTED_PROXIES,
    ConfigError,
    IPNetwork,
    ServerUrl,
    parse_networks,
)

__all__ = ["ConfigError", "Settings"]


def _decode_master_key(raw: str | None) -> bytes:
    if raw is None:
        raise ConfigError(
            "master key missing: set master_key (base64 of 32 random bytes) or "
            "master_key_file, e.g. via CODE_SYNCER_MASTER_KEY"
        )
    try:
        key = base64.b64decode(raw, validate=True)
    except binascii.Error as exc:
        raise ConfigError("master key must be base64") from exc
    if len(key) != 32:
        raise ConfigError("master key must decode to exactly 32 bytes")
    return key


@dataclass
class Settings:
    data_dir: Path
    master_key: bytes
    database_url: str = ""
    key_version: int = 1
    lease_seconds: int = 90
    probe_lease_seconds: int = 120  # design §9.5
    retry_max_attempts: int = 3
    retry_base_seconds: float = 10.0
    reaper_interval_seconds: float = 5.0
    session_hours: int = 12
    run_background: bool = True
    # Network (design §12.1, ADR-0014).
    server_url: ServerUrl | None = None
    trusted_proxies: list[IPNetwork] = field(default_factory=lambda: list(DEFAULT_TRUSTED_PROXIES))
    tls_cert: Path | None = None
    tls_key: Path | None = None
    hsts_max_age: int = DEFAULT_HSTS_MAX_AGE
    # Data retention (design §14.3).
    retention: RetentionSection = field(default_factory=RetentionSection)
    cleanup_delay_seconds: float = 60.0  # first clean-up after start
    cleanup_interval_seconds: float = 24 * 3600.0
    cleanup_budget_seconds: float = 2.0  # per background tick
    # Notifications (design §13).
    notifications: NotificationsSection = field(default_factory=NotificationsSection)
    notify_interval_seconds: float = 5.0
    expiry_check_interval_seconds: float = 3600.0  # credential reminders (design §11.2)

    @property
    def log_max_bytes(self) -> int:
        return self.retention.log_max_mb * 1024 * 1024

    @property
    def native_tls(self) -> bool:
        return self.tls_cert is not None and self.tls_key is not None

    def __post_init__(self) -> None:
        if not self.database_url:
            self.database_url = f"sqlite:///{self.data_dir / 'code-syncer.db'}"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @classmethod
    def from_config(cls, config: Config) -> Settings:
        server = config.server
        return cls(
            data_dir=config.data_dir.resolve(),
            master_key=_decode_master_key(
                read_secret(config.master_key, config.master_key_file, "master_key")
            ),
            database_url=config.database.url,
            server_url=ServerUrl.parse(server.url) if server.url else None,
            trusted_proxies=parse_networks(",".join(server.trusted_proxies)),
            tls_cert=server.tls.cert,
            tls_key=server.tls.key,
            hsts_max_age=server.hsts_max_age,
            lease_seconds=server.scheduling.lease_seconds,
            retry_max_attempts=server.scheduling.retry_max_attempts,
            retry_base_seconds=server.scheduling.retry_base_seconds,
            retention=config.retention,
            notifications=config.notifications,
        )
