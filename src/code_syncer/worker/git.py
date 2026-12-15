"""Hardened git CLI invocation (design §8.7, ADR-0007).

* isolated HOME, no system/global config, no credential helpers, no prompts;
* only https/ssh transports; hooks disabled; objects fsck'd on fetch;
* HTTPS credentials via GIT_ASKPASS + environment, never in URLs or argv;
* SSH keys and host keys via per-run files and a fixed ssh command (design §8.9);
* every call honours the run's cancel event and deadline.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_syncer.core import ssh
from code_syncer.core.errors import ErrorCode, match_git_error
from code_syncer.core.protocol import RemoteSpec
from code_syncer.core.redact import redact
from code_syncer.worker import winjob

log = logging.getLogger(__name__)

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
# Windows needs these for any network access (SYSTEMROOT) and to start helpers
# (design §8.10, ADR-0025). TEMP/TMP and the home directories point into the run instead.
WINDOWS_PASSTHROUGH_ENV = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
IS_WINDOWS = os.name == "nt"


def is_plain_http(remote: RemoteSpec) -> bool:
    return remote.url.startswith("http://")


def arg_batches(args: list[str], max_chars: int) -> list[list[str]]:
    """Split arguments so each batch's command line stays under ``max_chars``."""
    batches: list[list[str]] = []
    size = 0
    for arg in args:
        if not batches or size + len(arg) + 3 > max_chars:
            batches.append([])
            size = 0
        batches[-1].append(arg)
        size += len(arg) + 3
    return batches


MIN_GIT_VERSION = (2, 32)  # rev-list --filter=object:type (design §16, ADR-0023)
# Caches use reftable (2.45); schannel with a server's own CA checks IP address names
# from cURL 8.11, which Git for Windows ships from 2.47.1 (design §8.10, ADR-0025).
MIN_GIT_VERSION_WINDOWS = (2, 48)
# Characters of a whole git command line: some commands take many arguments, and
# Windows caps a command line at 32767 characters (design §16).
COMMAND_BUDGET = 30_000 if os.name == "nt" else 256_000


_install_dir: list[Path] = []  # found once; a failed lookup is tried again


def git_install_dir() -> Path | None:
    """The Git for Windows installation the git on PATH belongs to, or None."""
    if _install_dir:
        return _install_dir[0]
    try:
        out = subprocess.run(
            ["git", "--exec-path"], capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
    except OSError, subprocess.SubprocessError:
        return None
    parents = Path(out).parents  # <install>/mingw64/libexec/git-core
    if not out or len(parents) < 3:
        return None
    _install_dir.append(parents[2])
    return parents[2]


def windows_tool(*parts: str) -> Path | None:
    """A program shipped with Git for Windows, such as its ssh, if it is there."""
    root = git_install_dir()
    tool = root.joinpath(*parts) if root is not None else None
    return tool if tool is not None and tool.is_file() else None


GIT_SSH = ("usr", "bin", "ssh.exe")  # Git's own ssh, never Windows' OpenSSH
GIT_SH = ("usr", "bin", "sh.exe")  # runs the askpass script


def git_version_problem(windows: bool = IS_WINDOWS) -> str | None:
    """Why the git on PATH cannot serve a worker, or None when it can."""
    try:
        out = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, check=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git is not usable: {exc}"
    found = re.search(r"(\d+)\.(\d+)", out)
    if found is None:
        return f"cannot read the git version from {out.strip()!r}"
    minimum = MIN_GIT_VERSION_WINDOWS if windows else MIN_GIT_VERSION
    if (int(found[1]), int(found[2])) < minimum:
        need = ".".join(map(str, minimum))
        return f"git {need} or later is required, found {out.strip()!r}"
    if windows:
        for tool in (GIT_SSH, GIT_SH):
            if windows_tool(*tool) is None:
                return (
                    f"{'/'.join(tool)} is missing from the Git for Windows installation:"
                    " install the full Git for Windows (not MinGit)"
                )
        try:  # an optional component of the Git for Windows installer
            subprocess.run(["git", "lfs", "version"], capture_output=True, check=True, timeout=30)
        except OSError, subprocess.SubprocessError:
            return "git-lfs is missing: install Git for Windows with its Git LFS component"
    return None


def _kill_posix_group(proc: subprocess.Popen[bytes]) -> None:
    """POSIX: git and everything it started (Windows uses a Job Object instead)."""
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


@dataclass
class _Ender:
    """How to end a started git with everything it started, and to let go of it."""

    kill: Callable[[], None]
    close: Callable[[], None]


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
    raw_stdout: bytes = b""  # only when asked for (``raw=True``)


class GitSession:
    """Scratch space for one run: isolated HOME, askpass script, CA files."""

    def __init__(
        self,
        control: Control,
        log: Callable[[str], None],
        secrets: Sequence[str],
        scratch: Path | None = None,
    ) -> None:
        """``scratch`` is where the run directory goes (the system temp dir if None);
        on Windows the worker keeps it under its own directory (design §8.10)."""
        self.control = control
        self._log = log
        self.secrets = list(secrets)
        self.root = Path(tempfile.mkdtemp(prefix="code-syncer-run-", dir=scratch))
        self.home = self.root / "home"
        self.hooks = self.root / "hooks"
        self.tmp = self.root / "tmp"
        self.home.mkdir()
        self.hooks.mkdir()
        self.tmp.mkdir()
        self.askpass = self.root / "askpass.sh"
        _write_lf(self.askpass, ASKPASS_SCRIPT)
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
            _write_lf(path, remote.ca_bundle)
            self._ca_files[remote.id] = path
        return path

    def _ssh_command(self, remote: RemoteSpec) -> str:
        """ssh with only this remote's key and host keys, nothing from the host (§8.9)."""
        command = self._ssh_commands.get(remote.id)
        if command is not None:
            return command
        address = ssh.parse_address(remote.url)
        root = self.root.as_posix()  # ssh on Windows takes C:/... paths
        if re.search(r"[\s%$'\"\\]", root):
            # ssh expands % and $ in these paths and splits and unquotes known-hosts paths.
            raise GitError(
                ErrorCode.INTERNAL_ERROR,
                f"the temp directory {self.root} has a space, quote, \\, % or $: SSH cannot use it",
            )
        program = "ssh"
        if IS_WINDOWS:  # before any file is written: nothing to clean up if it fails
            git_ssh = windows_tool(*GIT_SSH)
            if git_ssh is None:
                raise GitError(ErrorCode.INTERNAL_ERROR, "Git for Windows' ssh is missing")
            program = git_ssh.as_posix()
        key = self.root / f"ssh-key-{remote.id}"
        # The run directory is already private on Windows too: CPython creates
        # mkdtemp's 0o700 directory with an ACL for the owner, SYSTEM and Administrators
        # only, so the key is never readable by others before its own ACL is set.
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o600)
        with os.fdopen(fd, "wb") as out:  # bytes: ssh rejects a key with CRLF
            out.write(ssh.normalize_key(remote.credential.secret).encode())
        if IS_WINDOWS:
            try:
                _restrict_to_owner(key)
            except (OSError, subprocess.SubprocessError) as exc:
                with contextlib.suppress(OSError):  # close() removes it anyway
                    key.unlink(missing_ok=True)
                raise GitError(
                    ErrorCode.INTERNAL_ERROR, f"cannot restrict access to the SSH key: {exc}"
                ) from exc
        known = self.root / f"known-hosts-{remote.id}"
        _write_lf(known, ssh.known_hosts_file(remote.ssh_known_hosts or "", address))
        options = [
            "IdentitiesOnly=yes",
            "IdentityAgent=none",
            "BatchMode=yes",
            "PasswordAuthentication=no",
            "KbdInteractiveAuthentication=no",
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={known.as_posix()}",
            "GlobalKnownHostsFile=/dev/null",
            "ConnectTimeout=30",
            "ServerAliveInterval=15",
            "ServerAliveCountMax=4",
        ]
        args = [program, "-F", "/dev/null", "-i", key.as_posix(), "-l", remote.credential.username]
        for option in options:
            args += ["-o", option]
        command = shlex.join(args)
        self._ssh_commands[remote.id] = command
        return command

    def _env(self, remote: RemoteSpec | None) -> dict[str, str]:
        credential = remote.credential if remote is not None else None
        names = PASSTHROUGH_ENV + (WINDOWS_PASSTHROUGH_ENV if IS_WINDOWS else ())
        env = {k: os.environ[k] for k in names if k in os.environ}
        if IS_WINDOWS:
            # Git's sh and ssh look at TMPDIR too: none of them uses the host's.
            env.update(
                TEMP=str(self.tmp),
                TMP=str(self.tmp),
                TMPDIR=str(self.tmp),
                USERPROFILE=str(self.home),
            )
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
            # A multiplexing ssh master would outlive the run and escape cancellation.
            "lfs.ssh.automultiplex=false",
        ]
        if IS_WINDOWS:
            # The Windows certificate store, as git elsewhere on the host would use;
            # never the backend picked at install time (design §8.10, ADR-0025).
            opts += ["http.sslBackend=schannel", "http.schannelCheckRevoke=best-effort"]
        if remote is not None and is_plain_http(remote):
            # Only remotes registered with an http:// URL may use plain HTTP (ADR-0013).
            opts.append("protocol.http.allow=always")
        ca = self._ca_file(remote) if remote is not None else None
        if ca is not None:
            if IS_WINDOWS:  # schannel ignores sslCAInfo unless told to use it
                opts.append("http.schannelUseSSLCAInfo=true")
            opts.append(f"http.sslCAInfo={ca}")
        args: list[str] = []
        for opt in opts:
            args += ["-c", opt]
        return args

    def command(
        self, args: Sequence[str], remote: RemoteSpec | None = None, cwd: Path | None = None
    ) -> list[str]:
        """The full command line ``run`` starts."""
        trust: list[str] = []
        if cwd is not None:
            # The worker's own directory, whoever created it: an administrator running
            # the worker in a console leaves caches the service account does not own,
            # which Git would refuse as dubious ownership (design §8.6). Only protected
            # configuration such as -c can set this, and only the worker writes there.
            trust = ["-c", f"safe.directory={cwd.resolve().as_posix()}"]
        return ["git", *self._config(remote), *trust, *args]

    def _start(self, cmd: list[str], **kwargs: Any) -> tuple[subprocess.Popen[bytes], _Ender]:
        """Start git so that cancelling can also stop the helpers it starts (git-lfs,
        git-remote-https, ssh), which hold its pipes open: its own process group on
        POSIX, a Job Object on Windows (design §8.10, ADR-0026)."""
        if sys.platform == "win32":
            job = winjob.Job()

            def end() -> None:
                if not job.terminate():
                    # Closing the only handle ends the job all the same (kill on close).
                    log.warning("TerminateJobObject refused; closing the job instead")
                    job.close()
                    with contextlib.suppress(OSError):  # and git itself, at the least
                        proc.kill()

            ender = _Ender(end, job.close)  # ready before git exists: nothing in between
            try:
                proc = subprocess.Popen(
                    cmd,
                    stderr=subprocess.PIPE,
                    creationflags=winjob.CREATE_SUSPENDED | winjob.CREATE_NO_WINDOW,
                    **kwargs,
                )
            except BaseException:
                job.close()
                raise
            try:
                job.start(proc)
            except BaseException as exc:  # also Ctrl+C: never leave git suspended
                proc.kill()
                proc.communicate()
                job.close()
                if isinstance(exc, winjob.JobError):
                    raise GitError(ErrorCode.INTERNAL_ERROR, f"cannot start git: {exc}") from exc
                raise
            return proc, ender
        proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, start_new_session=True, **kwargs)
        return proc, _Ender(lambda: _kill_posix_group(proc), lambda: None)

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        remote: RemoteSpec | None = None,
        stdin: str | None = None,
        check: bool = True,
        quiet: bool = False,
        raw: bool = False,
        stdout_to: Path | None = None,
    ) -> GitResult:
        """Run git. ``quiet`` keeps stderr of expected-to-fail probes out of the run log;
        ``stdout_to`` writes the output to that file instead of holding it in memory."""
        self.control.check()
        self.log("$ git " + " ".join(args))
        cmd = self.command(args, remote, cwd)
        # Input goes through an unlinked temp file, not a pipe: communicate() cannot keep
        # feeding a pipe across the timeout retries used for cancellation polling.
        with (
            tempfile.TemporaryFile() as stdin_file,
            open(stdout_to or os.devnull, "wb") as out_file,
        ):
            if stdin is not None:
                stdin_file.write(stdin.encode())
                stdin_file.seek(0)
            proc, end = self._start(
                cmd,
                cwd=cwd,
                env=self._env(remote),
                stdin=stdin_file if stdin is not None else subprocess.DEVNULL,
                stdout=out_file if stdout_to is not None else subprocess.PIPE,
            )
            try:
                while True:
                    try:
                        raw_out, raw_err = proc.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if (
                            self.control.cancel.is_set()
                            or time.monotonic() >= self.control.deadline
                        ):
                            end.kill()
                            proc.communicate()
                            self.control.check()
            finally:
                end.close()
        # Ref names are bytes to git. A name that is not UTF-8 comes out escaped
        # (``\xNN``), which no valid ref name contains, so it fails alone as an
        # invalid name instead of breaking the decoding of the whole listing.
        raw_out = raw_out or b""  # None when the output went to ``stdout_to``
        out = raw_out.decode("utf-8", "backslashreplace")
        err = raw_err.decode("utf-8", "replace")
        if err.strip() and not (quiet and proc.returncode != 0):
            self.log(err.rstrip())
        result = GitResult(proc.returncode, out, err, raw_out if raw else b"")
        if self.control.cancel.is_set() and (
            proc.returncode < 0 or (sys.platform == "win32" and proc.returncode != 0)
        ):
            # A signal from elsewhere ended git as the run was being stopped (one sent
            # to the whole service, say): that is the interruption, not a git failure.
            # A git that exited by itself keeps its result, such as a push's refs.
            # Windows cannot tell "ended" from "failed": any failure counts (ADR-0026).
            raise Canceled()
        if check and proc.returncode != 0:
            raise self.error(err, limit=2000)
        return result


_O_BINARY = getattr(os, "O_BINARY", 0)  # Windows: no newline translation
# By full path: a bare name is looked up in the current directory first on Windows.
ICACLS = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "icacls.exe")


def _write_lf(path: Path, text: str) -> None:
    """Write text with \n line ends on every platform: ssh and sh reject \r\n."""
    path.write_bytes(text.encode())


def _restrict_to_owner(path: Path) -> None:
    """Windows: only the account running the worker may use the key (design §8.10).

    Git's ssh does not need this to accept the key; it keeps other accounts out."""
    subprocess.run(
        [ICACLS, str(path), "/inheritance:r", "/grant:r", f"*{_current_sid()}:F"],
        capture_output=True,
        check=True,
        timeout=30,
    )


@functools.cache
def _current_sid() -> str:
    """The SID of the account this process runs as (also a virtual service account)."""
    if sys.platform != "win32":
        raise OSError("only on Windows")
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    token = wintypes.HANDLE()
    token_query, token_user = 0x0008, 1
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, token_user, buffer, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(token)


REMOVE_ATTEMPTS = 5
LOCK_ATTEMPTS = 10
ERROR_SHARING_VIOLATION = 32  # the file is open in another process


def _writable(func: Callable[[str], object], name: str, exc: BaseException) -> None:
    """rmtree on Windows: git makes pack files read-only, which cannot be deleted so."""
    if not isinstance(exc, PermissionError) or func not in (os.unlink, os.rmdir):
        raise exc
    os.chmod(name, stat.S_IWRITE)
    func(name)


def remove_tree(path: Path, *, wait: float = 1.0) -> None:
    """Delete a cache, retrying while another process (an antivirus scan, say) still
    holds a file open (design §8.10)."""
    for attempt in range(REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(path, onexc=_writable)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt == REMOVE_ATTEMPTS - 1:
                raise GitError(
                    ErrorCode.INTERNAL_ERROR, f"cannot delete the cache {path.name}: {exc}"
                ) from exc
            time.sleep(wait)


class Scratch:
    """Windows: this worker's directory for run directories, under the cache directory
    (design §8.10). Beside it, ``<name>.lock`` is created first and stays open while
    the worker runs: Windows will not delete an open file. A starting worker removes
    the directories whose lock is gone or can be deleted, which a crash or a kill left
    behind with keys in them, and that nothing else would ever remove."""

    def __init__(self, base: Path) -> None:
        self._closing = threading.Lock()
        base.mkdir(parents=True, exist_ok=True)
        # Each lock is checked as its directory is found: a lock is made before its
        # directory, so a worker starting meanwhile is seen as live.
        for old in base.glob("worker-*"):
            if old.is_dir() and not _held(base / f"{old.name}.lock"):
                try:
                    shutil.rmtree(old, onexc=_writable)
                except FileNotFoundError:
                    pass  # another worker starting at the same time removed it
                except OSError as exc:
                    log.warning("cannot remove leftover run files in %s: %s", old, exc)
        for lock in base.glob("worker-*.lock"):  # locks whose directory is gone
            if not lock.with_suffix("").exists():
                _held(lock)
        for _ in range(LOCK_ATTEMPTS):
            name = f"worker-{os.urandom(6).hex()}"
            self._lock_path = base / f"{name}.lock"
            try:
                self._lock: int | None = os.open(
                    self._lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                )
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError(f"no free lock name in {base}")
        self.path = base / name
        try:
            self.path.mkdir()
        except OSError:
            os.close(self._lock)
            self._lock = None
            with contextlib.suppress(OSError):
                self._lock_path.unlink()
            raise

    def close(self) -> None:
        """Remove the directory, then the lock: should the directory stay behind, the
        next worker finds it without a lock and removes it. Safe from any thread."""
        with self._closing:
            self._close()

    def _close(self) -> None:
        if self._lock is None:
            return
        try:
            shutil.rmtree(self.path, onexc=_writable)
        except OSError as exc:
            if self.path.exists():
                log.warning("cannot remove run files in %s: %s", self.path, exc)
        os.close(self._lock)
        self._lock = None
        with contextlib.suppress(OSError):
            self._lock_path.unlink()


def _held(lock: Path) -> bool:
    """Whether a live worker holds this lock open; removes it if not."""
    for _ in range(2):
        try:
            lock.unlink()
            return False
        except FileNotFoundError:
            return False
        except PermissionError as exc:
            if getattr(exc, "winerror", None) == ERROR_SHARING_VIOLATION:
                return True
            with contextlib.suppress(OSError):  # read-only, as restored from a backup
                os.chmod(lock, stat.S_IWRITE)
    log.warning("cannot remove the stale lock %s", lock)
    return True
