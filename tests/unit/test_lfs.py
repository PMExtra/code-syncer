"""LFS pointer parsing as git-lfs does it (REQ-EXE-05, ADR-0023, design §8.5)."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

import code_syncer.worker.git as git_module
from code_syncer.worker.git import (
    Canceled,
    Control,
    GitError,
    GitSession,
    arg_batches,
    git_version_problem,
)
from code_syncer.worker.lfs import LfsObject, failed_objects, parse_pointer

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
    runs its own ssh and sh (ADR-0025): Git for Windows 2.48."""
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


def test_argument_batches() -> None:
    assert arg_batches([], 100) == []
    assert arg_batches(["a" * 10] * 5, 30) == [["a" * 10, "a" * 10]] * 2 + [["a" * 10]]
    assert arg_batches(["a" * 50], 10) == [["a" * 50]]  # one oversized argument alone


def test_git_ended_from_outside_while_stopping_is_an_interruption_req_exe_03(
    tmp_path: Path,
) -> None:
    """A git that a signal from elsewhere ends as the run is being stopped is the
    interruption, not a git failure to classify (design §9.3). One that exits by itself
    keeps its result: a push that failed for some refs has still delivered the others."""
    control = Control(deadline=time.monotonic() + 60)

    def stop_as_git_starts(line: str) -> None:
        if line.startswith("$ git"):
            control.cancel.set()

    session = GitSession(control, stop_as_git_starts, [])
    try:
        for check in (True, False):
            control.cancel.clear()
            with pytest.raises(Canceled):
                # The alias's shell is git's child: it signals git, as systemd would.
                session.run(
                    ["-c", "alias.die=!kill -TERM $PPID", "die"],
                    cwd=tmp_path,
                    check=check,
                )
        control.cancel.clear()
        missing = ["rev-parse", "--verify", "refs/none"]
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
