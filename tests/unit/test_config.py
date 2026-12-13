"""Deployment configuration sources (REQ-CFG-01, REQ-CFG-02, ADR-0016, M1 acceptance #9)."""

from __future__ import annotations

import base64
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_syncer.cli import ADMIN_FLAGS, SERVER_FLAGS, WORKER_FLAGS, _config, build_parser
from code_syncer.config import env_name, env_names, load_config, read_secret, setting_paths
from code_syncer.core.net import ConfigError
from code_syncer.server.config import Settings
from code_syncer.worker.tls import INSECURE_ACK_VALUE, worker_tls


def _yaml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def test_env_name_mapping_req_cfg_01() -> None:
    assert env_name("server.tls.cert") == "CODE_SYNCER_SERVER__TLS__CERT"
    assert env_name("master_key") == "CODE_SYNCER_MASTER_KEY"
    assert env_name("worker.tls.insecure_ack") == "CODE_SYNCER_WORKER__TLS__INSECURE_ACK"
    paths = list(setting_paths())
    assert "server.trusted_proxies" in paths and "worker.token_file" in paths
    assert len(set(env_names())) == len(paths)


def test_precedence_cli_env_yaml_default_req_cfg_01(tmp_path: Path) -> None:
    config_file = _yaml(
        tmp_path,
        "server:\n  port: 9000\n  host: 0.0.0.0\n  url: https://file.example\n"
        "  tls:\n    cert: /file/cert.pem\n",
    )
    env = {
        "CODE_SYNCER_SERVER__PORT": "9100",
        "CODE_SYNCER_SERVER__URL": "https://env.example",
        "CODE_SYNCER_SERVER__TLS__KEY": "/env/key.pem",
    }
    config = load_config(config_file, {"server.port": 9200, "server.host": None}, env)
    assert config.server.port == 9200  # CLI
    assert config.server.url == "https://env.example"  # env over file
    assert config.server.host == "0.0.0.0"  # noqa: S104 - file; unset CLI flag does not override
    # Sources merge per leaf: cert from the file, key from the environment.
    assert config.server.tls.cert == Path("/file/cert.pem")
    assert config.server.tls.key == Path("/env/key.pem")
    assert config.server.hsts_max_age == 2592000  # default


def test_config_file_from_env_and_errors_req_cfg_01(tmp_path: Path) -> None:
    config_file = _yaml(tmp_path, "worker:\n  concurrency: 8\n")
    config = load_config(env={"CODE_SYNCER_CONFIG": str(config_file)})
    assert config.worker.concurrency == 8
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "missing.yaml", env={})
    with pytest.raises(ConfigError, match="mapping"):
        load_config(_yaml(tmp_path, "- a\n"), env={})
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(_yaml(tmp_path, "server: [\n"), env={})


def test_unknown_or_invalid_settings_refused_req_cfg_01(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"server\.tls\.crt"):
        load_config(_yaml(tmp_path, "server:\n  tls:\n    crt: x\n"), env={})
    with pytest.raises(ConfigError, match="bogus"):
        load_config(_yaml(tmp_path, "bogus: 1\n"), env={})
    with pytest.raises(ConfigError, match=r"server\.port \(CODE_SYNCER_SERVER__PORT\)"):
        load_config(env={"CODE_SYNCER_SERVER__PORT": "eighty"})
    with pytest.raises(ConfigError, match=r"worker\.tls\.verify"):
        load_config(env={"CODE_SYNCER_WORKER__TLS__VERIFY": "maybe"})


def test_unknown_env_warns_and_is_ignored_req_cfg_01(caplog: pytest.LogCaptureFixture) -> None:
    env = {
        "CODE_SYNCER_WORKER_TOKEN": "old-name",  # renamed to CODE_SYNCER_WORKER__TOKEN
        "CODE_SYNCER_SERVER__TSL__CERT": "typo",
        "CODE_SYNCER_GIT_PASSWORD": "not a setting",
        "CODE_SYNCER_CONFIG": "",
        "CODE_SYNCER_SERVER__URL": "",  # empty means unset
    }
    with caplog.at_level(logging.WARNING, logger="code_syncer.config"):
        config = load_config(env=env)
    warned = {r.args[0] for r in caplog.records if r.args}  # type: ignore[index]
    assert warned == {"CODE_SYNCER_WORKER_TOKEN", "CODE_SYNCER_SERVER__TSL__CERT"}
    assert config.worker.token is None and config.server.url is None


def test_lists_from_env_req_cfg_01() -> None:
    config = load_config(env={"CODE_SYNCER_SERVER__TRUSTED_PROXIES": "10.0.0.0/8, ::1"})
    assert config.server.trusted_proxies == ["10.0.0.0/8", "::1"]
    config = load_config(env={"CODE_SYNCER_SERVER__TRUSTED_PROXIES": "[]"})
    assert config.server.trusted_proxies == []


def test_retention_and_scheduling_settings_req_aud_07_req_cfg_01(tmp_path: Path) -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    defaults = Settings.from_config(load_config(env={"CODE_SYNCER_MASTER_KEY": key}))
    assert defaults.retention.unchanged_days == 7 and defaults.retention.failed_days == 90
    assert defaults.retention.changed_days is None  # successful changes kept for good
    assert defaults.retention.log_days == 365 and defaults.retention.audit_days == 365
    assert defaults.log_max_bytes == 10 * 1024 * 1024
    assert (defaults.lease_seconds, defaults.retry_max_attempts) == (90, 3)
    assert defaults.retry_base_seconds == 10.0

    config_file = _yaml(
        tmp_path,
        "retention:\n  changed_days: 730\n  log_max_mb: 2\n"
        "server:\n  scheduling:\n    lease_seconds: 120\n    retry_max_attempts: 0\n",
    )
    env = {
        "CODE_SYNCER_MASTER_KEY": key,
        "CODE_SYNCER_RETENTION__UNCHANGED_DAYS": "3",
        "CODE_SYNCER_SERVER__SCHEDULING__RETRY_BASE_SECONDS": "30",
    }
    settings = Settings.from_config(load_config(config_file, env=env))
    assert settings.retention.unchanged_days == 3 and settings.retention.changed_days == 730
    assert settings.log_max_bytes == 2 * 1024 * 1024
    assert (settings.lease_seconds, settings.retry_max_attempts) == (120, 0)
    assert settings.retry_base_seconds == 30.0

    for name, value in [
        ("RETENTION__UNCHANGED_DAYS", "0"),
        ("RETENTION__LOG_MAX_MB", "2048"),
        ("SERVER__SCHEDULING__LEASE_SECONDS", "10"),
        ("SERVER__SCHEDULING__RETRY_MAX_ATTEMPTS", "11"),
    ]:
        with pytest.raises(ConfigError, match=name.lower().replace("__", r"\.")):
            load_config(env={f"CODE_SYNCER_{name}": value})


def test_secrets_req_cfg_02(tmp_path: Path) -> None:
    key = base64.b64encode(os.urandom(32)).decode()
    key_file = tmp_path / "master.key"
    key_file.write_text(f"{key}\n")
    config = load_config(env={"CODE_SYNCER_MASTER_KEY_FILE": str(key_file)})
    settings = Settings.from_config(config)
    assert base64.b64encode(settings.master_key).decode() == key
    both = load_config(env={"CODE_SYNCER_MASTER_KEY": key, "CODE_SYNCER_MASTER_KEY_FILE": "x"})
    with pytest.raises(ConfigError, match="only one"):
        Settings.from_config(both)
    with pytest.raises(ConfigError, match="master key missing"):
        Settings.from_config(load_config(env={}))
    worker = load_config(_yaml(tmp_path, "worker:\n  token: tok-Secret-1\n"), env={}).worker
    assert read_secret(worker.token, worker.token_file, "worker.token") == "tok-Secret-1"
    assert "tok-Secret-1" not in repr(worker)


def test_secrets_have_no_cli_flags_req_cfg_02() -> None:
    parser = build_parser()
    flags = {
        option
        for sub in parser._subparsers._group_actions  # type: ignore[union-attr]
        for command in sub.choices.values()  # type: ignore[union-attr]
        for action in command._actions
        for option in action.option_strings
    }
    assert not {f for f in flags if "key" in f and f != "--tls-key"}
    assert not {f for f in flags if "token" in f or "ack" in f}
    for table in (SERVER_FLAGS, WORKER_FLAGS, ADMIN_FLAGS):
        assert set(table.values()) <= set(setting_paths())


def test_cli_flags_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_file = _yaml(tmp_path, "worker:\n  server_url: https://file.example\n  concurrency: 2\n")
    monkeypatch.setenv("CODE_SYNCER_WORKER__CONCURRENCY", "3")
    args = build_parser().parse_args(["worker", "--config", str(config_file), "--concurrency", "5"])
    worker = _config(args, WORKER_FLAGS).worker
    assert (worker.server_url, worker.concurrency) == ("https://file.example", 5)


def test_insecure_ack_from_config_file(tmp_path: Path) -> None:
    config_file = _yaml(
        tmp_path,
        f"worker:\n  tls:\n    verify: none\n    insecure_ack: {INSECURE_ACK_VALUE}\n",
    )
    tls = load_config(config_file, env={}).worker.tls
    assert worker_tls("https://a.example", tls.verify, tls.ca_file, tls.insecure_ack).mode == "none"


def test_cli_uses_config_file_end_to_end(tmp_path: Path) -> None:
    key_file = tmp_path / "master.key"
    key_file.write_text(base64.b64encode(os.urandom(32)).decode())
    data_dir = tmp_path / "data"
    config_file = _yaml(tmp_path, f"data_dir: {data_dir}\nmaster_key_file: {key_file}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CODE_SYNCER_")}
    result = subprocess.run(
        [sys.executable, "-m", "code_syncer", "migrate", "--config", str(config_file)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (data_dir / "code-syncer.db").exists()
    bad = _yaml(tmp_path, "server:\n  prot: 1\n")
    result = subprocess.run(
        [sys.executable, "-m", "code_syncer", "migrate", "--config", str(bad)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2 and "server.prot" in result.stderr
