"""A local sshd serving git repositories, for SSH transport tests (design §8.9)."""

from __future__ import annotations

import getpass
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

SSHD = shutil.which("sshd") or "/usr/sbin/sshd"


@dataclass
class SshServer:
    port: int
    user: str
    host_key_line: str  # "type base64", the server's host key
    client_key: str  # private key text the server accepts
    client_public: str  # its public key line
    other_key: str  # private key text it does not

    def url(self, prefix: Path) -> str:
        return f"ssh://{self.user}@127.0.0.1:{self.port}{prefix}"


def _keygen(path: Path) -> None:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def running_sshd(tmp: Path) -> Iterator[SshServer]:
    if not os.path.exists(SSHD) or shutil.which("ssh-keygen") is None:
        pytest.skip("OpenSSH server not installed")
    if os.geteuid() == 0:
        Path("/run/sshd").mkdir(exist_ok=True)  # sshd's privilege separation directory
    tmp.mkdir(parents=True, exist_ok=True)
    for name in ("host", "client", "other"):
        _keygen(tmp / name)
    (tmp / "authorized_keys").write_text((tmp / "client.pub").read_text())
    port = _free_port()
    config = tmp / "sshd_config"
    config.write_text(
        "\n".join(
            [
                f"Port {port}",
                "ListenAddress 127.0.0.1",
                f"HostKey {tmp / 'host'}",
                f"AuthorizedKeysFile {tmp / 'authorized_keys'}",
                "PidFile none",
                "UsePAM no",
                "StrictModes no",
                "PermitRootLogin prohibit-password",
                "PasswordAuthentication no",
                "KbdInteractiveAuthentication no",
                "LogLevel ERROR",
                "",
            ]
        )
    )
    proc = subprocess.Popen(
        [SSHD, "-D", "-e", "-f", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            if proc.poll() is not None:
                err = proc.stderr.read().decode() if proc.stderr else ""
                pytest.skip(f"sshd did not start: {err.strip()}")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        host = (tmp / "host.pub").read_text().split()
        yield SshServer(
            port=port,
            user=getpass.getuser(),
            host_key_line=f"{host[0]} {host[1]}",
            client_key=(tmp / "client").read_text(),
            client_public=(tmp / "client.pub").read_text().strip(),
            other_key=(tmp / "other").read_text(),
        )
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        if proc.stderr is not None:
            proc.stderr.close()
