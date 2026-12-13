"""Hardened git CLI invocation (design §8.7, ADR-0007).

* isolated HOME, no system/global config, no credential helpers, no prompts;
* only https/ssh transports; hooks disabled; objects fsck'd on fetch;
* HTTPS credentials via GIT_ASKPASS + environment, never in URLs or argv;
* SSH keys and host keys via per-run files and a fixed ssh command (design §8.9);
* every call honours the run's cancel event and deadline.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from code_syncer.core import ssh
from code_syncer.core.errors import ErrorCode, match_git_error
from code_syncer.core.protocol import RemoteSpec
from code_syncer.core.redact import redact

ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  Username*) printf '%s\\n' "$CODE_SYNCER_GIT_USERNAME" ;;
  *) printf '%s\\n' "$CODE_SYNCER_GIT_PASSWORD" ;;
esac
"""
PASSTHROUGH_ENV = (
    "PATH",
    "LANG",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "TMPDIR",
)


def is_plain_http(remote: RemoteSpec) -> bool:
    return remote.url.startswith("http://")


class GitError(Exception):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Canceled(Exception):
    pass


@dataclass
class Control:
    """Cancellation and deadline shared by everything a run executes."""

    deadline: float
    cancel: threading.Event = field(default_factory=threading.Event)

    def check(self) -> None:
        if self.cancel.is_set():
            raise Canceled()
        if time.monotonic() >= self.deadline:
            raise GitError(ErrorCode.TIMEOUT, "run exceeded its timeout")


@dataclass
class GitResult:
    returncode: int
    stdout: str
    stderr: str


class GitSession:
    """Scratch space for one run: isolated HOME, askpass script, CA files."""

    def __init__(
        self, control: Control, log: Callable[[str], None], secrets: Sequence[str]
    ) -> None:
        self.control = control
        self._log = log
        self.secrets = list(secrets)
        self.root = Path(tempfile.mkdtemp(prefix="code-syncer-run-"))
        self.home = self.root / "home"
        self.hooks = self.root / "hooks"
        self.home.mkdir()
        self.hooks.mkdir()
        self.askpass = self.root / "askpass.sh"
        self.askpass.write_text(ASKPASS_SCRIPT)
        self.askpass.chmod(0o700)
        self._ca_files: dict[str, Path] = {}
        self._ssh_commands: dict[str, str] = {}

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def log(self, text: str) -> None:
        self._log(redact(text, self.secrets))

    def error(self, stderr: str, *, limit: int) -> GitError:
        """Classify a git failure; the run log records which pattern decided, if any."""
        code, pattern = match_git_error(stderr)
        self.log(f"error class: {code} (pattern: {pattern or 'none'})")
        return GitError(code, redact(stderr.strip(), self.secrets)[-limit:])

    def _ca_file(self, remote: RemoteSpec) -> Path | None:
        if not remote.ca_bundle:
            return None
        path = self._ca_files.get(remote.id)
        if path is None:
            path = self.root / f"ca-{remote.id}.pem"
            path.write_text(remote.ca_bundle)
            self._ca_files[remote.id] = path
        return path

    def _ssh_command(self, remote: RemoteSpec) -> str:
        """ssh with only this remote's key and host keys, nothing from the host (§8.9)."""
        command = self._ssh_commands.get(remote.id)
        if command is not None:
            return command
        address = ssh.parse_address(remote.url)
        if re.search(r"[\s%$'\"\\]", str(self.root)):
            # ssh expands % and $ in these paths and splits and unquotes known-hosts paths.
            raise GitError(
                ErrorCode.INTERNAL_ERROR,
                f"the temp directory {self.root} has a space, quote, \\, % or $: SSH cannot use it",
            )
        key = self.root / f"ssh-key-{remote.id}"
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(ssh.normalize_key(remote.credential.secret))
        known = self.root / f"known-hosts-{remote.id}"
        known.write_text(ssh.known_hosts_file(remote.ssh_known_hosts or "", address))
        options = [
            "IdentitiesOnly=yes",
            "IdentityAgent=none",
            "BatchMode=yes",
            "PasswordAuthentication=no",
            "KbdInteractiveAuthentication=no",
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={known}",
            "GlobalKnownHostsFile=/dev/null",
            "ConnectTimeout=30",
            "ServerAliveInterval=15",
            "ServerAliveCountMax=4",
        ]
        args = ["ssh", "-F", "/dev/null", "-i", str(key), "-l", remote.credential.username]
        for option in options:
            args += ["-o", option]
        command = shlex.join(args)
        self._ssh_commands[remote.id] = command
        return command

    def _env(self, remote: RemoteSpec | None) -> dict[str, str]:
        credential = remote.credential if remote is not None else None
        env = {k: os.environ[k] for k in PASSTHROUGH_ENV if k in os.environ}
        env.update(
            HOME=str(self.home),
            LC_ALL="C",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_ASKPASS=str(self.askpass),
        )
        if remote is not None and credential is not None and credential.kind == "ssh_key":
            env["GIT_SSH_COMMAND"] = self._ssh_command(remote)
            env["GIT_SSH_VARIANT"] = "ssh"
        elif credential is not None:
            env["CODE_SYNCER_GIT_USERNAME"] = credential.username
            env["CODE_SYNCER_GIT_PASSWORD"] = credential.secret
        return env

    def _config(self, remote: RemoteSpec | None) -> list[str]:
        opts = [
            "protocol.allow=never",
            "protocol.https.allow=always",
            "protocol.ssh.allow=always",
            f"core.hooksPath={self.hooks}",
            "fetch.fsckObjects=true",
            "credential.helper=",
            "http.sslVerify=true",
            "http.lowSpeedLimit=1000",
            "http.lowSpeedTime=60",
            "advice.pushUpdateRejected=false",
        ]
        if remote is not None and is_plain_http(remote):
            # Only remotes registered with an http:// URL may use plain HTTP (ADR-0013).
            opts.append("protocol.http.allow=always")
        ca = self._ca_file(remote) if remote is not None else None
        if ca is not None:
            opts.append(f"http.sslCAInfo={ca}")
        args: list[str] = []
        for opt in opts:
            args += ["-c", opt]
        return args

    def command(self, args: Sequence[str], remote: RemoteSpec | None = None) -> list[str]:
        """The full command line ``run`` starts."""
        return ["git", *self._config(remote), *args]

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        remote: RemoteSpec | None = None,
        stdin: str | None = None,
        check: bool = True,
        quiet: bool = False,
    ) -> GitResult:
        """Run git. ``quiet`` keeps stderr of expected-to-fail probes out of the run log."""
        self.control.check()
        self.log("$ git " + " ".join(args))
        cmd = self.command(args, remote)
        # Input goes through an unlinked temp file, not a pipe: communicate() cannot keep
        # feeding a pipe across the timeout retries used for cancellation polling.
        with tempfile.TemporaryFile() as stdin_file:
            if stdin is not None:
                stdin_file.write(stdin.encode())
                stdin_file.seek(0)
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=self._env(remote),
                stdin=stdin_file if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            while True:
                try:
                    raw_out, raw_err = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if self.control.cancel.is_set() or time.monotonic() >= self.control.deadline:
                        proc.kill()
                        proc.communicate()
                        self.control.check()
        # Ref names are bytes to git. A name that is not UTF-8 comes out escaped
        # (``\xNN``), which no valid ref name contains, so it fails alone as an
        # invalid name instead of breaking the decoding of the whole listing.
        out = raw_out.decode("utf-8", "backslashreplace")
        err = raw_err.decode("utf-8", "replace")
        if err.strip() and not (quiet and proc.returncode != 0):
            self.log(err.rstrip())
        result = GitResult(proc.returncode, out, err)
        if check and proc.returncode != 0:
            raise self.error(err, limit=2000)
        return result
