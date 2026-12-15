"""Git work per run does not grow with what did not change (design §8.3, §16,
REQ-NFR-03)."""

from __future__ import annotations

import os
import subprocess
from collections import Counter
from typing import Any

import pytest

from code_syncer.worker import executor
from code_syncer.worker.git import GitSession
from tests.integration.conftest import Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    seen: Counter[str] = Counter()
    original = GitSession.run

    def run(self: GitSession, args: Any, **kwargs: Any) -> Any:
        seen[str(args[0])] += 1
        seen[" ".join(map(str, args[:2]))] += 1
        return original(self, args, **kwargs)

    monkeypatch.setattr(GitSession, "run", run)
    return seen


def test_req_nfr_03_unchanged_source_is_not_fetched_again(
    platform: Platform, git_server: GitHttpServer, commands: Counter[str]
) -> None:
    p, git = platform, git_server
    for name in ("src", "dst"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    git.set_refs("src.git", {"refs/heads/main": c1, "refs/heads/dev": c1})
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "t", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]["id"]

    def sync() -> str:
        run_id = p.api.post(p.t(f"/jobs/{job}/sync"), {}, expect=202)["run_id"]
        commands.clear()
        assert p.agent.run_once() == 1
        status: str = p.api.get(p.t(f"/runs/{run_id}"))["status"]
        return status

    assert sync() == "succeeded" and commands["fetch"] == 1
    assert sync() == "succeeded" and commands["fetch"] == 0  # nothing new to fetch

    c2 = git.commit("src.git", "c2", c1)
    git.set_ref("src.git", "refs/heads/dev", c2)
    assert sync() == "succeeded" and commands["fetch"] == 1
    assert git.refs("dst.git")["refs/heads/dev"] == c2


def test_fast_forward_checks_are_shared_across_targets(
    platform: Platform, git_server: GitHttpServer, commands: Counter[str]
) -> None:
    """Both targets hold the same old tips: each (old, new) pair is decided once, and
    the presence of every old tip is checked in a single process."""
    p, git = platform, git_server
    for name in ("src", "a", "b"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    c2 = git.commit("src.git", "c2", c1)
    elsewhere = git.commit("a.git", "unrelated")
    for target in ("a.git", "b.git"):
        git.git(target, "fetch", "--quiet", str(git.root / "src.git"), f"{c1}:refs/heads/main")
        git.git(target, "fetch", "--quiet", str(git.root / "src.git"), f"{c1}:refs/heads/dev")
    git.git("b.git", "fetch", "--quiet", str(git.root / "a.git"), f"{elsewhere}:refs/tmp/x")
    git.set_refs("src.git", {"refs/heads/main": c2, "refs/heads/dev": c2, "refs/heads/x": c2})
    git.set_ref("a.git", "refs/heads/x", elsewhere)  # unknown to the source: not ff
    git.set_ref("b.git", "refs/heads/x", elsewhere)
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "a", "target", "a.git"),
                remote(setup, "b", "target", "b.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "non_ff": "skip"}],
        },
        expect=201,
    )["job"]["id"]
    run_id = p.api.post(p.t(f"/jobs/{job}/sync"), {}, expect=202)["run_id"]
    commands.clear()
    assert p.agent.run_once() == 1
    assert commands["cat-file --batch-check=%(objecttype)"] == 1
    assert commands["merge-base"] == 1  # (c1, c2), shared by four items
    # Without LFS objects, the LFS scan is one history walk per target (design §8.5).
    assert commands["rev-list"] == 2 and commands["lfs"] == 0
    items = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    outcome = {r["target_ref"]: r["status"] for r in items}
    assert outcome == {
        "refs/heads/main": "success",
        "refs/heads/dev": "success",
        "refs/heads/x": "skipped",
    }
    for target in ("a.git", "b.git"):
        refs = git.refs(target)
        assert refs["refs/heads/main"] == refs["refs/heads/dev"] == c2
        assert refs["refs/heads/x"] == elsewhere


def test_pushes_are_split_into_batches(
    platform: Platform,
    git_server: GitHttpServer,
    commands: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p, git = platform, git_server
    monkeypatch.setattr(executor, "PUSH_BATCH", 2)
    for name in ("src", "dst"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    git.set_refs("src.git", {f"refs/heads/b{i}": c1 for i in range(5)})
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "t", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]["id"]
    run_id = p.api.post(p.t(f"/jobs/{job}/sync"), {}, expect=202)["run_id"]
    commands.clear()
    assert p.agent.run_once() == 1
    assert commands["push"] == 3  # 2 + 2 + 1
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "succeeded"
    assert git.refs("dst.git") == git.refs("src.git")


def test_push_budget_leaves_room_for_the_rest_of_the_command(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Windows limit is for the whole command line, URL and options included."""
    p, git = platform, git_server
    budgets: list[int] = []
    split = executor.push_batches

    def recording(items: Any, max_refs: int, max_chars: int) -> Any:
        budgets.append(max_chars)
        return split(items, max_refs, max_chars)

    monkeypatch.setattr(executor, "push_batches", recording)
    for name in ("src", "dst"):
        git.create_repo(name)
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c1"))
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "t", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]["id"]
    p.api.post(p.t(f"/jobs/{job}/sync"), {}, expect=202)
    assert p.agent.run_once() == 1
    [budget] = budgets
    url = f"{git.url}/dst.git"
    # The URL, the CA file and hooks paths and the fixed options are all taken off.
    assert budget < executor.PUSH_COMMAND_BUDGET - len(url) - len("push --porcelain")


def test_long_ref_names_stay_under_the_command_line_limit_req_nfr_01(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many long ref names with the real budget: every git command line stays under
    Windows' 32767 characters, the push is split, and every ref arrives (design §16)."""
    p, git = platform, git_server
    lengths: list[tuple[str, int]] = []
    original = GitSession.command

    def command(self: GitSession, args: Any, *rest: Any, **kwargs: Any) -> list[str]:
        cmd = original(self, args, *rest, **kwargs)
        lengths.append((str(args[0]), len(subprocess.list2cmdline(cmd))))
        return cmd

    monkeypatch.setattr(GitSession, "command", command)
    for name in ("src", "dst"):
        git.create_repo(name)
    sha = git.commit("src.git", "c1")
    names = {f"refs/heads/{i:03d}-" + "n" * 190: sha for i in range(300)}
    git.set_refs("src.git", names)
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "t", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]["id"]
    run_id = p.api.post(p.t(f"/jobs/{job}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "succeeded"
    assert git.refs("dst.git") == git.refs("src.git")
    pushes = [n for verb, n in lengths if verb == "push"]
    if os.name == "nt":
        assert max(n for _, n in lengths) < 32767
        assert len(pushes) > 1  # 300 refs of about 200 characters, twice each
    else:  # one push fits the larger POSIX budget
        assert max(n for _, n in lengths) < executor.PUSH_COMMAND_BUDGET
