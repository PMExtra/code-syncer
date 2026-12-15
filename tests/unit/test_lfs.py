"""LFS pointer parsing as git-lfs does it (REQ-EXE-05, ADR-0023, design §8.5)."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import code_syncer.worker.git as git_module
import code_syncer.worker.lfs as lfs_module
from code_syncer.worker.git import (
    IS_WINDOWS,
    Canceled,
    Control,
    GitError,
    GitSession,
    arg_batches,
    git_version_problem,
)
from code_syncer.worker.lfs import LfsObject, LfsScanner, failed_objects, parse_pointer

OID = "4d7a214614ab2935c943f9e0ff69d22eadbb8f32b1258daaa5e2ca24d17e2393"
POINTER = f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize 12345\n"


def test_lfs_pointers_req_exe_05() -> None:
    assert parse_pointer(POINTER.encode()) == LfsObject(OID, 12345)
    ext = f"ext-0-foo sha256:{'0' * 64}\next-1-bar sha256:{'1' * 64}\n"
    for content in (
        POINTER.rstrip("\n"),  # git-lfs trims surrounding whitespace
        "\n  " + POINTER + "\n\n",
        POINTER.replace("\n", "\r\n"),
        POINTER.replace("\noid", "\n\noid"),  # blank lines are skipped
        POINTER.replace("\noid", "\n" + ext + "oid"),
        POINTER.replace("\nsize", "\n" + ext + "size"),
        POINTER.replace("git-lfs.github.com", "hawser.github.com"),
        POINTER.replace("https://git-lfs.github.com/spec/v1", "http://git-media.io/v/2"),
        POINTER.replace("12345", "+12345"),  # what Go's ParseInt accepts
        POINTER + "\u00a0\u3000",  # Go trims Unicode spaces too
        # A repeated extension key: the last value counts.
        POINTER.replace("\noid", f"\next-0-a nonsense\next-0-a sha256:{'0' * 64}\noid"),
        POINTER.replace("\noid", f"\next-0-aé sha256:{'0' * 64}\noid"),  # a prefix match
    ):
        assert parse_pointer(content.encode()) is not None, content
    for content in (
        "",
        POINTER.replace("v1", "v2"),
        POINTER.replace("sha256:", "sha1:"),
        POINTER.replace(OID, OID.upper()),
        POINTER.replace("12345", "-1"),
        POINTER.replace("12345", "١٢"),  # non-ASCII digits
        POINTER.replace("12345", str(2**63)),
        POINTER + "x y\n",  # a line after size
        POINTER + ext,  # extensions after size
        POINTER.replace("\noid", "\nfoo bar\noid"),  # an unknown key
        POINTER.replace("\noid", f"\next-0-a sha256:{'0' * 64}\next-0-b sha256:{'1' * 64}\noid"),
        POINTER.replace("\noid", "\next-0-a nonsense\noid"),
        f"oid sha256:{OID}\nversion https://git-lfs.github.com/spec/v1\nsize 1\n",
        POINTER.replace("size 12345\n", ""),
        POINTER.replace("\nsize", "\nsize\nsize"),
        POINTER + " " * 1024,  # too large to be a pointer
        "\xff" + POINTER,
        POINTER + "\x1c",  # not a space to Go, unlike str.strip()
    ):
        assert parse_pointer(content.encode("utf-8", "surrogateescape")) is None, content


def test_lfs_failed_objects_req_exe_05() -> None:
    stderr = f"[{OID}] object refused: [422] object refused\nerror: failed to push\n"
    assert failed_objects(stderr) == {OID}
    assert failed_objects("batch response: LFS is not enabled\n") == set()


def test_git_version_check_req_exe_05(monkeypatch: pytest.MonkeyPatch) -> None:
    def version(text: str, windows: bool = False) -> str | None:
        done = subprocess.CompletedProcess([], 0, stdout=text)
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: done)
        return git_version_problem(windows)

    assert version("git version 2.47.3\n") is None
    assert version("git version 2.32.0.windows.1\n") is None
    assert "2.32 or later" in (version("git version 2.30.2\n") or "")
    assert "cannot read" in (version("nonsense\n") or "")


def test_windows_needs_git_for_windows_2_48_with_its_ssh_req_nfr_01_adr_0025(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows caches use reftable, schannel checks IP names from cURL 8.11, and git
    runs its own ssh and sh (ADR-0025): Git for Windows 2.48, with git-lfs."""
    done = subprocess.CompletedProcess([], 0, stdout="git version 2.47.1.windows.1\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: done)
    assert "2.48 or later" in (git_version_problem(windows=True) or "")
    done.stdout = "git version 2.48.1.windows.1\n"
    present = {("usr", "bin", "ssh.exe"), ("usr", "bin", "sh.exe")}
    monkeypatch.setattr(
        git_module, "windows_tool", lambda *parts: Path("x") if parts in present else None
    )
    assert git_version_problem(windows=True) is None
    present.discard(("usr", "bin", "ssh.exe"))
    assert "usr/bin/ssh.exe is missing" in (git_version_problem(windows=True) or "")
    present.add(("usr", "bin", "ssh.exe"))

    def no_lfs(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["git", "lfs"]:
            raise subprocess.CalledProcessError(1, args)
        return done

    monkeypatch.setattr(subprocess, "run", no_lfs)
    assert "git-lfs is missing" in (git_version_problem(windows=True) or "")


def test_argument_batches() -> None:
    assert arg_batches([], 100) == []
    assert arg_batches(["a" * 10] * 5, 30) == [["a" * 10, "a" * 10]] * 2 + [["a" * 10]]
    assert arg_batches(["a" * 50], 10) == [["a" * 50]]  # one oversized argument alone


def test_refs_bringing_lfs_objects_are_found_in_batches_req_exe_05(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """for-each-ref --contains takes a commit per argument: on Windows its command line
    must stay under the limit too (design §8.5, §16)."""
    repo = tmp_path / "repo"

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
        return done.stdout.decode().strip()

    repo.mkdir()
    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.invalid")
    tips: dict[str, str] = {}
    blobs: set[str] = set()
    for i in range(6):  # each ref adds its own pointer, two refs add nothing
        git("checkout", "-q", "--orphan", f"b{i}")
        name = "lfs.bin" if i < 4 else "plain.txt"
        (repo / name).write_text(POINTER.replace("12345", str(i + 1)) if i < 4 else f"{i}\n")
        git("add", "-A")
        git("commit", "-q", "-m", str(i))
        if i < 4:
            blobs.add(git("rev-parse", f"HEAD:{name}"))
        tips[f"b{i}"] = git("rev-parse", "HEAD")
        git("update-ref", f"refs/code-syncer/source/b{i}", "HEAD")
        git("rm", "-q", "-r", "--cached", ".")
        (repo / name).unlink()
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    contains: list[int] = []
    run = session.run

    def counting(args: list[str], **kwargs: object) -> object:
        if args[0] == "for-each-ref":
            contains.append(sum(a.startswith("--contains=") for a in args))
        return run(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(session, "run", counting)
    fixed = sum(
        len(a) + 3
        for a in session.command(
            ["for-each-ref", "--format=%(objectname)", lfs_module.NS], cwd=repo
        )
    )
    monkeypatch.setattr(lfs_module, "COMMAND_BUDGET", fixed + 2 * (len("--contains=") + 40 + 3))
    try:
        hit = LfsScanner(session, repo).introducers(blobs, list(tips.values()), [])
    finally:
        session.close()
    assert hit == {tips[f"b{i}"] for i in range(4)}
    assert contains == [2, 2]


def test_git_ended_from_outside_while_stopping_is_an_interruption_req_exe_03(
    tmp_path: Path,
) -> None:
    """A git that a signal from elsewhere ends as the run is being stopped is the
    interruption, not a git failure to classify (design §9.3). On POSIX one that exits
    by itself keeps its result: a push that failed for some refs has still delivered
    the others. Windows cannot tell the two apart, so there any failure while stopping
    is the interruption and only a git that succeeds keeps its result (ADR-0026)."""
    control = Control(deadline=time.monotonic() + 60)
    stopping = True

    def stop_as_git_starts(line: str) -> None:
        if stopping and line.startswith("$ git"):
            control.cancel.set()

    # The alias's shell is git's child. On POSIX it signals git, as systemd would; on
    # Windows, where it cannot reach git's process, git fails as it would when ended.
    ended = "!exit 3" if IS_WINDOWS else "!kill -TERM $PPID"
    session = GitSession(control, stop_as_git_starts, [])
    try:
        for check in (True, False):
            control.cancel.clear()
            with pytest.raises(Canceled):
                session.run(["-c", f"alias.die={ended}", "die"], cwd=tmp_path, check=check)
        stopping = False  # git succeeds, cancel or not: a slow start must not matter
        control.cancel.clear()
        assert session.run(["version"], cwd=tmp_path).returncode == 0
        stopping = True
        missing = ["rev-parse", "--verify", "refs/none"]
        control.cancel.clear()
        if IS_WINDOWS:
            with pytest.raises(Canceled):
                session.run(missing, cwd=tmp_path, check=False)
        else:
            assert session.run(missing, cwd=tmp_path, check=False).returncode == 128
            control.cancel.clear()
            with pytest.raises(GitError):
                session.run(missing, cwd=tmp_path)
    finally:
        session.close()


def test_cancel_stops_git_helpers_req_exe_05(tmp_path: Path) -> None:
    """Helpers git starts (git-lfs, ssh) hold its pipes: cancelling kills them all."""
    control = Control(deadline=time.monotonic() + 60)
    session = GitSession(control, lambda _: None, [])
    try:
        threading.Timer(0.5, control.cancel.set).start()
        started = time.monotonic()
        with pytest.raises(Canceled):
            # A shell alias runs as git's child, like git-lfs; it holds the pipes for 30 s.
            session.run(["-c", "alias.slow=!sleep 30; :", "slow"], cwd=tmp_path)
        assert time.monotonic() - started < 10
    finally:
        session.close()


@pytest.mark.skipif(not IS_WINDOWS, reason="console control events are Windows'")
def test_ctrl_break_reaches_the_worker_not_its_git_adr_0026(tmp_path: Path) -> None:
    """Ctrl+Break and Ctrl+C go to every process on a console. git runs on its own
    hidden console, so only the worker sees them and decides how git ends, as
    KillMode=mixed does under systemd (ADR-0026)."""
    script = tmp_path / "child.py"
    script.write_text(
        "import signal, sys, time\n"
        "from code_syncer.worker.git import Control, GitSession\n"
        "signal.signal(signal.SIGBREAK, lambda *_: print('break', flush=True))\n"
        "s = GitSession(Control(time.monotonic() + 60), lambda _: None, [])\n"
        "print('ready', flush=True)\n"
        "r = s.run(['-c', 'alias.slow=!sleep 3; echo done', 'slow'], cwd=s.root)\n"
        "print(r.returncode, r.stdout.strip(), flush=True)\n"
        "s.close()\n"
    )
    child = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"
        time.sleep(1)  # git is running its alias by now
        child.send_signal(getattr(signal, "CTRL_BREAK_EVENT", 0))
        out, _ = child.communicate(timeout=30)
    finally:
        child.kill()
    assert out.split("\n")[:2] == ["break", "0 done"], out
