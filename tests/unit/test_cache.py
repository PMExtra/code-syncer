"""The worker's cache repository (design §8.6, §8.10, ADR-0025)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import code_syncer.worker.git as git_module
from code_syncer.core.errors import ErrorCode
from code_syncer.worker.executor import RunExecutor
from code_syncer.worker.git import (
    IS_WINDOWS,
    Canceled,
    Control,
    GitError,
    GitSession,
    Scratch,
    remove_tree,
)

WHO, WHAT = ("AUTHOR", "COMMITTER"), ("NAME", "EMAIL")


def _ensure(repo: Path, control: Control, log: list[str] | None = None) -> None:
    session = GitSession(control, (log if log is not None else []).append, [])
    try:
        RunExecutor._ensure_cache(SimpleNamespace(git=session, repo=repo))  # type: ignore[arg-type]
    finally:
        session.close()


def _control() -> Control:
    return Control(deadline=time.monotonic() + 60, cancel=threading.Event())


def _ref_format(repo: Path) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--show-ref-format"],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.strip() or "files"  # git before 2.45 has only files


def test_remove_tree_deletes_read_only_files(tmp_path: Path) -> None:
    """git makes pack files read-only, which Windows will not delete as they are."""
    pack = tmp_path / "cache.git" / "objects" / "pack"
    pack.mkdir(parents=True)
    (pack / "p.pack").write_bytes(b"x")
    os.chmod(pack / "p.pack", stat.S_IREAD)
    remove_tree(tmp_path / "cache.git", wait=0)
    assert not (tmp_path / "cache.git").exists()
    remove_tree(tmp_path / "gone.git", wait=0)  # nothing to delete is fine


def test_remove_tree_retries_then_fails_req_nfr_01_adr_0025(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file held open (an antivirus scan, say) is retried 5 times, then the run fails
    with the reason instead of using the old cache."""
    calls: list[Path] = []

    def busy(path: Path, **_: object) -> None:
        calls.append(path)
        raise PermissionError("in use")

    monkeypatch.setattr(shutil, "rmtree", busy)
    with pytest.raises(GitError) as caught:
        remove_tree(tmp_path / "cache.git", wait=0)
    assert caught.value.code is ErrorCode.INTERNAL_ERROR
    assert "cannot delete the cache cache.git" in caught.value.message
    assert len(calls) == git_module.REMOVE_ATTEMPTS == 5


def test_cache_check_failing_during_a_cancel_keeps_the_cache_req_exe_03(
    tmp_path: Path,
) -> None:
    """A check that fails while a cancel or stop is under way is an interruption: the
    failure may be the cancel's doing, and deleting the cache would make the next run
    fetch everything again (design §8.6)."""
    repo = tmp_path / "job.git"
    repo.mkdir()  # fails the check, as a check that the cancel ended would
    (repo / "keep").write_bytes(b"x")
    control = _control()

    def cancel_on_check(line: str) -> None:
        if line.startswith("$ git rev-parse"):
            control.cancel.set()

    session = GitSession(control, cancel_on_check, [])
    try:
        with pytest.raises(Canceled):
            RunExecutor._ensure_cache(SimpleNamespace(git=session, repo=repo))  # type: ignore[arg-type]
    finally:
        session.close()
    assert (repo / "keep").is_file()


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows caches only (ADR-0025)")
def test_windows_caches_use_reftable_req_nfr_01_adr_0025(tmp_path: Path) -> None:
    """NTFS folds case: with ref files, main and Main overwrite each other or crash
    git, and names such as con or a"b cannot be files at all. A cache of the files
    format, as made before, is rebuilt."""
    repo = tmp_path / "job.git"
    subprocess.run(["git", "init", "--bare", "--quiet", str(repo)], check=True)
    assert _ref_format(repo) == "files"
    log: list[str] = []
    _ensure(repo, _control(), log)
    assert _ref_format(repo) == "reftable"
    assert any("rebuilding" in line for line in log)
    _ensure(repo, _control())  # a reftable cache is kept as it is
    empty = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "tree", "-w", "--stdin"],
        input=b"",
        capture_output=True,
        check=True,
    ).stdout.strip()
    commit = subprocess.run(
        ["git", "-C", str(repo), "commit-tree", empty.decode(), "-m", "x"],
        capture_output=True,
        check=True,
        env={**os.environ, **{f"GIT_{who}_{what}": "t" for who in WHO for what in WHAT}},
    ).stdout.strip()
    refs = [b"refs/heads/main", b"refs/heads/Main", b"refs/heads/con", b'refs/heads/a"b']
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "--stdin"],
        input=b"".join(b"update " + ref + b" " + commit + b"\n" for ref in refs),
        check=True,
    )
    listed = subprocess.run(
        ["git", "-C", str(repo), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        check=True,
    ).stdout.split()
    assert sorted(listed) == sorted(refs)


@pytest.mark.skipif(not IS_WINDOWS, reason="relies on Windows keeping open files")
def test_worker_clears_run_directories_left_by_a_crash_adr_0025(tmp_path: Path) -> None:
    """On Windows run directories, keys included, live under the cache directory, where
    no system cleanup reaches them. A starting worker removes those of workers that are
    gone (lock deletable, or no lock at all) and keeps those of a worker still running."""
    base = tmp_path / "cache" / "tmp"
    live = Scratch(base)
    (live.path / "code-syncer-run-live").mkdir()
    crashed = base / "worker-old"
    (crashed / "code-syncer-run-abc").mkdir(parents=True)
    (crashed / "code-syncer-run-abc" / "ssh-key-r").write_bytes(b"secret")
    (base / "worker-old.lock").write_bytes(b"")
    os.chmod(base / "worker-old.lock", stat.S_IREAD)  # restored read-only
    lockless = base / "worker-half"  # its lock removed, the rest left behind
    (base / "worker-gone.lock").write_bytes(b"")  # its directory already removed
    (lockless / "code-syncer-run-def").mkdir(parents=True)
    try:
        new = Scratch(base)
        try:
            assert not crashed.exists() and not (base / "worker-old.lock").exists()
            assert not lockless.exists()
            assert not (base / "worker-gone.lock").exists()
            assert (live.path / "code-syncer-run-live").exists()
            assert new.path.parent == base and new.path != live.path
        finally:
            new.close()
        new.close()  # twice is fine
    finally:
        live.close()
    assert not live.path.exists() and not list(base.glob("*.lock"))


@pytest.mark.skipif(not IS_WINDOWS, reason="the scratch directory is Windows'")
def test_closing_a_worker_releases_its_directory_adr_0025(tmp_path: Path) -> None:
    from code_syncer.worker.agent import WorkerAgent

    agent = WorkerAgent(SimpleNamespace(), tmp_path / "cache")  # type: ignore[arg-type]
    assert agent.scratch is not None and agent.scratch.is_dir()
    agent.close()
    agent.close()  # twice is fine
    assert not agent.scratch.exists()
    assert not list((tmp_path / "cache" / "tmp").glob("*.lock"))
