"""Deployment configuration: CLI flags > environment > YAML file > defaults.

Design §17, ADR-0016. Every setting lives in one Pydantic model; its environment
variable name is derived from its path (``server.tls.cert`` ->
``CODE_SYNCER_SERVER__TLS__CERT``), so adding a field is all it takes to add a
setting. Shared by Server and Worker, so it must not import either package.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from code_syncer.core.net import ConfigError

log = logging.getLogger(__name__)

ENV_PREFIX = "CODE_SYNCER_"
ENV_NESTED_DELIMITER = "__"
CONFIG_FILE_ENV = "CODE_SYNCER_CONFIG"
# CODE_SYNCER_* variables that are not settings (design §17.2).
NON_SETTING_ENV = frozenset(
    {CONFIG_FILE_ENV, "CODE_SYNCER_GIT_USERNAME", "CODE_SYNCER_GIT_PASSWORD"}
)
DEFAULT_HSTS_MAX_AGE = 30 * 24 * 3600


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerTls(Section):
    cert: Path | None = None
    key: Path | None = None


class SchedulingSection(Section):
    """Run leases and automatic retries (design §9.3, §9.4)."""

    lease_seconds: int = Field(default=90, ge=30, le=3600)
    retry_max_attempts: int = Field(default=3, ge=0, le=10)
    retry_base_seconds: float = Field(default=10.0, ge=1, le=3600)


class ServerSection(Section):
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    url: str | None = None
    trusted_proxies: Annotated[list[str], NoDecode] = ["127.0.0.1", "::1"]
    hsts_max_age: int = Field(default=DEFAULT_HSTS_MAX_AGE, ge=0)
    tls: ServerTls = ServerTls()
    scheduling: SchedulingSection = SchedulingSection()

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        """Environment variables carry lists as comma-separated strings."""
        if isinstance(value, str):
            text = value.strip()
            if text in ("", "[]"):
                return []
            return [item.strip() for item in text.split(",") if item.strip()]
        return value


class RetentionSection(Section):
    """How long history is kept, in days (REQ-AUD-07, design §14.3)."""

    unchanged_days: int = Field(default=7, ge=1)
    failed_days: int = Field(default=90, ge=1)
    changed_days: int | None = Field(default=None, ge=1)  # None: kept for good
    log_days: int = Field(default=365, ge=1)
    audit_days: int = Field(default=365, ge=1)
    log_max_mb: int = Field(default=10, ge=1, le=100)


class NotificationsSection(Section):
    """Quiet period and batching of notifications (REQ-NTF-03, design §13)."""

    quiet_hours: int = Field(default=24, ge=1, le=168)
    batch_seconds: int = Field(default=60, ge=0, le=600)


class DatabaseSection(Section):
    url: str = ""


class WorkerTls(Section):
    verify: Literal["ca", "none"] = "ca"
    ca_file: Path | None = None
    insecure_ack: str | None = None


class WorkerSection(Section):
    server_url: str | None = None
    token: SecretStr | None = None
    token_file: Path | None = None
    cache_dir: Path = Path("cache")
    concurrency: int = Field(default=4, ge=1, le=64)
    tls: WorkerTls = WorkerTls()


@dataclass(frozen=True)
class _Load:
    yaml_data: Mapping[str, Any]
    env: Mapping[str, str]


_LOAD: ContextVar[_Load] = ContextVar("code_syncer_config_load")


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_nested_delimiter=ENV_NESTED_DELIMITER,
        env_ignore_empty=True,
        extra="forbid",
    )

    data_dir: Path = Path("data")
    master_key: SecretStr | None = None
    master_key_file: Path | None = None
    database: DatabaseSection = DatabaseSection()
    server: ServerSection = ServerSection()
    retention: RetentionSection = RetentionSection()
    notifications: NotificationsSection = NotificationsSection()
    worker: WorkerSection = WorkerSection()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # init = CLI overrides; highest first.
        return (init_settings, _KnownEnvSource(settings_cls), _YamlSource(settings_cls))


class _KnownEnvSource(EnvSettingsSource):
    """Environment source reading only variables that name a setting."""

    def _load_env_vars(self) -> Mapping[str, str | None]:
        known = {name.lower() for name in env_names()}
        return {
            key.lower(): value
            for key, value in _LOAD.get().env.items()
            if key.lower() in known and value != ""
        }


class _YamlSource(PydanticBaseSettingsSource):
    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ returns the whole mapping

    def __call__(self) -> dict[str, Any]:
        return dict(_LOAD.get().yaml_data)


# ---- the mapping function -------------------------------------------------


def env_name(path: str) -> str:
    """``server.tls.cert`` -> ``CODE_SYNCER_SERVER__TLS__CERT`` (design §17.2)."""
    return ENV_PREFIX + ENV_NESTED_DELIMITER.join(path.split(".")).upper()


def setting_paths(model: type[BaseModel] = Config, prefix: str = "") -> Iterator[str]:
    """Dotted paths of every leaf setting."""
    for name, info in model.model_fields.items():
        annotation = info.annotation
        if isinstance(annotation, type) and issubclass(annotation, Section):
            yield from setting_paths(annotation, f"{prefix}{name}.")
        else:
            yield prefix + name


def env_names() -> list[str]:
    return [env_name(path) for path in setting_paths()]


# ---- loading --------------------------------------------------------------


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"config file {path} must contain a mapping at the top level")
    return data


def _nest(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """``{"server.tls.cert": x}`` -> ``{"server": {"tls": {"cert": x}}}``; skips None."""
    out: dict[str, Any] = {}
    for path, value in overrides.items():
        if value is None:
            continue
        *parents, leaf = path.split(".")
        node = out
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return out


def _describe(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        path = ".".join(str(part) for part in error["loc"])
        lines.append(f"{path} ({env_name(path)}): {error['msg']}")
    return "invalid configuration:\n  " + "\n  ".join(lines)


def load_config(
    config_file: str | Path | None = None,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> Config:
    """Merge CLI ``overrides`` (dotted paths), ``env`` and the YAML file."""
    env = dict(os.environ if env is None else env)
    config_file = config_file or env.get(CONFIG_FILE_ENV) or None
    yaml_data = _read_yaml(Path(config_file)) if config_file else {}
    known = set(env_names()) | NON_SETTING_ENV
    for key in sorted(env):
        if key.upper().startswith(ENV_PREFIX) and key.upper() not in known:
            log.warning("ignoring unknown environment variable %s", key)
    token = _LOAD.set(_Load(yaml_data, env))
    try:
        return Config(**_nest(overrides or {}))
    except ValidationError as exc:
        raise ConfigError(_describe(exc)) from exc
    finally:
        _LOAD.reset(token)


def read_secret(value: SecretStr | None, file: Path | None, path: str) -> str | None:
    """A secret given inline or as ``<path>_file`` (design §17.3)."""
    if value is not None and file is not None:
        raise ConfigError(f"set only one of {path} and {path}_file")
    if file is not None:
        try:
            return file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"cannot read {path}_file {file}: {exc.strerror or exc}") from exc
    return value.get_secret_value() if value is not None else None
