"""A local sshd serving git repositories, for SSH transport tests (design §8.9).

On Windows the tests always use the sshd of the default WSL distribution (Windows' own
OpenSSH server, where installed, has other paths and settings). It reaches the test
repositories through ``/mnt`` and needs git 2.45 or later there, for their reftable
format (design §16.1). Nothing is installed or changed on the host.
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

SSHD = shutil.which("sshd") or "/usr/sbin/sshd"
WSL = shutil.which("wsl.exe") if sys.platform == "win32" else None


@dataclass
class SshServer:
    port: int
    user: str
    host_key_line: str  # "type base64", the server's host key
    client_key: str  # private key text the server accepts
    client_public: str  # its public key line
    other_key: str  # private key text it does not
    # How the server names a local path: itself, or its /mnt form in WSL.
    server_path: Callable[[Path], str] = field(default=lambda path: str(path))

    def url(self, prefix: Path) -> str:
        return f"ssh://{self.user}@127.0.0.1:{self.port}{self.server_path(prefix)}"


def _keygen(path: Path) -> None:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _client_keys(tmp: Path) -> None:
    tmp.mkdir(parents=True, exist_ok=True)
    for name in ("client", "other"):
        _keygen(tmp / name)
    # Bytes: sshd in WSL reads it too, and would not take \r\n line ends.
    (tmp / "authorized_keys").write_bytes((tmp / "client.pub").read_bytes().replace(b"\r", b""))


def _wait_for(port: int, proc: subprocess.Popen[bytes], what: str) -> None:
    deadline = time.monotonic() + 20
    while True:
        if proc.poll() is not None:
            err = proc.stderr.read().decode() if proc.stderr else ""
            pytest.skip(f"{what} did not start: {err.strip()}")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def _server(tmp: Path, port: int, user: str, path: Callable[[Path], str]) -> SshServer:
    host = (tmp / "host.pub").read_text().split()
    return SshServer(
        port=port,
        user=user,
        host_key_line=f"{host[0]} {host[1]}",
        client_key=(tmp / "client").read_text(),
        client_public=(tmp / "client.pub").read_text().strip(),
        other_key=(tmp / "other").read_text(),
        server_path=path,
    )


def _config(port: int, host_key: str, authorized: str, pid: str = "none") -> str:
    return "\n".join(
        [
            f"Port {port}",
            "ListenAddress 127.0.0.1",
            f"HostKey {host_key}",
            f"AuthorizedKeysFile {authorized}",
            f"PidFile {pid}",
            "UsePAM no",
            "StrictModes no",
            "PermitRootLogin prohibit-password",
            "PasswordAuthentication no",
            "KbdInteractiveAuthentication no",
            "LogLevel ERROR",
            "",
        ]
    )


def running_sshd(tmp: Path) -> Iterator[SshServer]:
    if shutil.which("ssh-keygen") is None:
        pytest.skip("ssh-keygen not installed")
    if sys.platform == "win32":
        # Even where Windows' own OpenSSH server is installed: its paths and settings
        # differ, and WSL's is the one these tests are written for.
        problem = _wsl_problem()
        if problem:
            pytest.skip(problem)
        yield from _wsl_sshd(tmp)
    elif os.path.exists(SSHD):
        yield from _local_sshd(tmp)
    else:
        pytest.skip("OpenSSH server not installed")


def _local_sshd(tmp: Path) -> Iterator[SshServer]:
    if sys.platform != "win32" and os.geteuid() == 0:
        # sshd's privilege separation directory: it refuses a group- or world-writable one
        Path("/run/sshd").mkdir(exist_ok=True)
        Path("/run/sshd").chmod(0o755)
    _client_keys(tmp)
    _keygen(tmp / "host")
    port = _free_port()
    config = tmp / "sshd_config"
    config.write_text(_config(port, str(tmp / "host"), str(tmp / "authorized_keys")))
    proc = subprocess.Popen(
        [SSHD, "-D", "-e", "-f", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for(port, proc, "sshd")
        yield _server(tmp, port, getpass.getuser(), lambda path: str(path))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        if proc.stderr is not None:
            proc.stderr.close()


# Run in WSL: the host key must live on a Linux file system (sshd refuses one that
# /mnt shows as readable by all), so it is made there and its public half copied out.
WSL_SCRIPT = r"""set -e
# sshd's privilege separation directory, as root: sshd refuses a group- or world-writable
# one, and WSL1 may run with umask 000 (chmod also mends one an earlier run left so)
if [ "$(id -u)" = 0 ]; then mkdir -p /run/sshd && chmod 755 /run/sshd; fi
d=$(mktemp -d /tmp/code-syncer-sshd-XXXXXX)
ssh-keygen -q -t ed25519 -N "" -f "$d/host"
cp "$d/host.pub" "$1/host.pub"
cp "$1/authorized_keys" "$d/authorized_keys"
whoami > "$1/user"
echo "$d" > "$1/wsl-dir"
cat > "$d/sshd_config" <<EOF
$(cat "$1/sshd_config.in")
HostKey $d/host
AuthorizedKeysFile $d/authorized_keys
PidFile $d/pid
EOF
exec /usr/sbin/sshd -D -e -f "$d/sshd_config"
"""


def _wsl(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    assert WSL is not None
    return subprocess.run(  # type: ignore[call-overload,no-any-return]
        [WSL, "-e", *args],
        capture_output=True,
        text=True,
        timeout=60,
        # wsl.exe's own messages are UTF-16 unless asked otherwise.
        env={**os.environ, "WSL_UTF8": "1"},
        **kwargs,
    )


def _wsl_problem() -> str | None:
    """Why WSL cannot serve the SSH tests, or None when it can."""
    if WSL is None:
        return "no WSL: the SSH tests on Windows use WSL's sshd"
    try:
        usable = _wsl("true")
        if usable.returncode != 0:
            return f"WSL is not usable: {usable.stderr.strip() or usable.returncode}"
        probe = _wsl("test", "-x", "/usr/sbin/sshd")
        if probe.returncode == 1:
            return "no OpenSSH server: install openssh-server in WSL"
        if probe.returncode != 0:
            return f"WSL is not usable: {probe.stderr.strip() or probe.returncode}"
        git = _wsl("git", "--version")
        if git.returncode != 0:
            return "no git in WSL"
        version = git.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return f"WSL is not usable: {exc}"
    found = re.search(r"(\d+)\.(\d+)", version)
    if found is None or (int(found[1]), int(found[2])) < (2, 45):
        # The test repositories use reftable on Windows, as the worker's caches do.
        return f"git in WSL is older than 2.45: {version.strip()!r}"
    return None


def _wsl_path(path: Path) -> str:
    done = _wsl("wslpath", "-a", str(path))
    if done.returncode != 0 or not done.stdout.strip():
        raise RuntimeError(f"wslpath failed for {path}: {done.stderr.strip()}")
    return str(done.stdout.strip())


def _wsl_sshd(tmp: Path) -> Iterator[SshServer]:
    assert WSL is not None
    _client_keys(tmp)
    port = _free_port()
    # Without the lines that name files: the script adds them for its own directory.
    (tmp / "sshd_config.in").write_bytes(
        "\n".join(
            line
            for line in _config(port, "-", "-").splitlines()
            if not line.startswith(("HostKey", "AuthorizedKeysFile", "PidFile"))
        ).encode()
    )
    (tmp / "start.sh").write_bytes(WSL_SCRIPT.encode())
    here = _wsl_path(tmp)
    proc = subprocess.Popen(
        [WSL, "-e", "sh", f"{here}/start.sh", here],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for(port, proc, "sshd in WSL")
        user = (tmp / "user").read_text().strip()
        yield _server(tmp, port, user, _wsl_path)
    finally:
        try:
            wsl_dir = (tmp / "wsl-dir").read_text().strip() if (tmp / "wsl-dir").exists() else ""
            if wsl_dir:
                _wsl("sh", "-c", f'kill "$(cat {wsl_dir}/pid)"; rm -rf {wsl_dir}')
        finally:  # wsl.exe goes even if stopping sshd failed
            proc.terminate()
            proc.wait(timeout=10)
            if proc.stderr is not None:
                proc.stderr.close()
