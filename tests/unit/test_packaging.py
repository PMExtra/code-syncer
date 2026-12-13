"""The offline package's shipped files agree with the code (REQ-NFR-01, ADR-0024)."""

from __future__ import annotations

import re
from pathlib import Path

from code_syncer.config import load_config

PACKAGING = Path(__file__).resolve().parents[2] / "packaging"


def test_example_config_is_accepted_req_nfr_01() -> None:
    """install.sh copies it to /etc/code-syncer/config.yaml: an unknown or invalid key
    there would stop every service from starting."""
    config = load_config(PACKAGING / "files" / "config.example.yaml", env={})
    assert config.data_dir == Path("/var/lib/code-syncer")
    assert config.master_key_file == Path("/etc/code-syncer/master_key")
    assert config.worker.cache_dir == Path("/var/cache/code-syncer")


def test_units_match_the_install_layout_req_nfr_01() -> None:
    units = {p.stem: p.read_text() for p in (PACKAGING / "files" / "systemd").glob("*.service")}
    assert set(units) == {
        "code-syncer-server",
        "code-syncer-worker",
        "code-syncer-all-in-one",
    }
    for name, text in units.items():
        command = name.removeprefix("code-syncer-")
        assert (
            f"ExecStart=/opt/code-syncer/current/bin/code-syncer {command} "
            "--config /etc/code-syncer/config.yaml"
        ) in text
        assert "User=code-syncer" in text and "NoNewPrivileges=yes" in text
    # The all-in-one unit excludes the other two, and they exclude it.
    assert (
        "Conflicts=code-syncer-server.service code-syncer-worker.service"
        in units["code-syncer-all-in-one"]
    )
    assert "CacheDirectory=code-syncer" in units["code-syncer-worker"]
    # systemd must not signal git itself: a run whose git it killed would be reported
    # as a git failure instead of as interrupted (design §9.3).
    for name in ("code-syncer-worker", "code-syncer-all-in-one"):
        assert "KillMode=mixed" in units[name]


def test_pinned_downloads_have_hashes_req_nfr_01() -> None:
    pinned = dict(
        line.split("=", 1)
        for line in (PACKAGING / "versions.env").read_text().splitlines()
        if line and not line.startswith("#")
    )
    for arch in ("x86_64", "aarch64"):
        assert re.fullmatch(r"[0-9a-f]{64}", pinned[f"PYTHON_SHA256_{arch}"])
        assert re.fullmatch(r"[0-9a-f]{64}", pinned[f"GIT_LFS_SHA256_{arch}"])
    assert re.fullmatch(r"[0-9a-f]{64}", pinned["GIT_LFS_LICENSE_SHA256"])
    # The bundled runtime is the Python the project targets.
    assert pinned["PYTHON_VERSION"].startswith("3.15.")
