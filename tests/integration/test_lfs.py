"""LFS objects travel with their refs; failures stay with their refs.

REQ-EXE-05, ADR-0023, design §8.5.
"""

from __future__ import annotations

import hashlib
from typing import Any

from tests.integration.conftest import Platform, SyncSetup, register_git_server, remote
from tests.integration.git_server import GitHttpServer

A, B, C = b"A" * 5000, b"B" * 3000, b"C" * 2000


def _oid(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _job(p: Platform, setup: SyncSetup, targets: list[str], *, tags: bool = False) -> str:
    rules = [{"source_pattern": "refs/heads/*"}]
    if tags:
        rules.append({"source_pattern": "refs/tags/*"})
    body = {
        "name": "lfs",
        "remotes": [
            remote(setup, "source", "source", "src.git"),
            *(remote(setup, t, "target", f"{t}.git") for t in targets),
        ],
        "rules": rules,
    }
    return str(p.api.post(p.t("/jobs"), body, expect=201)["job"]["id"])


def _sync(p: Platform, job_id: str) -> tuple[str, dict[tuple[str, str], dict[str, Any]]]:
    run_id = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    run = p.api.get(p.t(f"/runs/{run_id}"))
    names = {r["id"]: r["name"] for r in p.api.get(p.t(f"/jobs/{job_id}"))["remotes"]}
    items = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    return run["status"], {(names[r["target_remote_id"]], r["target_ref"]): r for r in items}


def _uploads(git: GitHttpServer, repo: str) -> list[str]:
    prefix = f"/lfs-objects/{repo}/"
    return [path[len(prefix) :] for path, _ in git.requests if path.startswith(prefix)]


def test_lfs_objects_follow_their_refs_req_exe_05(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p, git = platform, git_server
    for name in ("src", "t1", "t2"):
        git.create_repo(name)
    c1 = git.commit_with_lfs("src.git", "c1", {"a.bin": A})
    # A source .lfsconfig must not redirect objects or credentials (ADR-0023).
    evil = {".lfsconfig": "[lfs]\n\turl = https://127.0.0.1:9/elsewhere\n"}
    c2 = git.commit_with_lfs("src.git", "c2", {"b.bin": B}, parent=c1, plain=evil)
    git.set_refs("src.git", {"refs/heads/main": c2, "refs/heads/plain": git.commit("src.git", "p")})
    git.lfs_disabled.add("t2.git")  # a target without LFS
    job = _job(p, register_git_server(p, git), ["t1", "t2"])

    status, results = _sync(p, job)
    assert status == "partial"
    # Both objects of main's history reach t1, a.bin although main's tip no longer has it.
    assert results["t1", "refs/heads/main"]["status"] == "success"
    assert sorted(_uploads(git, "t1.git")) == sorted([_oid(A), _oid(B)])
    assert git.lfs_object("t1.git", _oid(A)).read_bytes() == A
    failed = results["t2", "refs/heads/main"]
    assert (failed["status"], failed["reason_code"]) == ("failed", "LFS_ERROR")
    assert "LFS is not enabled" in failed["message"]
    assert "refs/heads/main" not in git.refs("t2.git")  # never pushed without its objects
    # A ref without LFS objects is unaffected, on either target.
    assert results["t1", "refs/heads/plain"]["status"] == "success"
    assert results["t2", "refs/heads/plain"]["status"] == "success"

    # Enabled later: the retry uploads from the cache without asking the source again.
    git.lfs_disabled.clear()
    git.requests.clear()
    status, results = _sync(p, job)
    assert status == "succeeded"
    assert results["t2", "refs/heads/main"]["status"] == "success"
    assert not any(path.startswith("/src.git/info/lfs") for path, _ in git.requests)
    assert sorted(_uploads(git, "t2.git")) == sorted([_oid(A), _oid(B)])

    # A new commit: only the object it introduces is looked at and uploaded, and the
    # tip's objects are enough: one download request, no walk of the source's history.
    git.requests.clear()
    c3 = git.commit_with_lfs("src.git", "c3", {"c.bin": C}, parent=c2)
    git.set_ref("src.git", "refs/heads/main", c3)
    status, _ = _sync(p, job)
    assert status == "succeeded"
    assert [path for path, _ in git.requests if path.startswith("/src.git/info/lfs")] == [
        "/src.git/info/lfs/objects/batch"
    ]
    assert _uploads(git, "t1.git") == [_oid(C)] and _uploads(git, "t2.git") == [_oid(C)]
    assert git.lfs_object("t2.git", _oid(C)).read_bytes() == C


def test_lfs_failures_stay_with_their_refs_req_exe_05(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p, git = platform, git_server
    for name in ("src", "t1"):
        git.create_repo(name)
    refused, kept = b"refused" * 500, b"kept" * 500
    lost = b"lost" * 500
    # More refused objects than fit in an error message, each on a branch of its own.
    many = [f"many-{n}".encode() * 300 for n in range(6)]
    r = git.commit_with_lfs("src.git", "r", {"r.bin": refused})
    k = git.commit_with_lfs("src.git", "k", {"k.bin": kept})
    merged = git.git("src.git", "commit-tree", f"{k}^{{tree}}", "-p", k, "-p", r, "-m", "m")
    # A ref built on the refused one brings it too, whatever its own objects.
    on_r = git.commit_with_lfs("src.git", "on-r", {"x.bin": b"x" * 100}, parent=r)
    git.set_refs(
        "src.git",
        {
            "refs/heads/refused": r,
            "refs/heads/also-refused": r,
            "refs/heads/on-refused": on_r,
            "refs/heads/kept": k,
            "refs/heads/lost": git.commit_with_lfs("src.git", "l", {"l.bin": lost}),
            "refs/heads/no-lfs": git.commit("src.git", "plain"),
            "refs/heads/merged": merged,  # brings the refused object through a merge
            **{
                f"refs/heads/many-{n}": git.commit_with_lfs("src.git", f"m{n}", {"m.bin": data})
                for n, data in enumerate(many)
            },
        },
    )
    git.tag("src.git", "v-refused", r)  # an annotated tag reaches its commit's objects
    git.tag("src.git", "v-kept", k)
    git.lfs_refused.update([_oid(refused), *(_oid(data) for data in many)])
    git.lfs_object("src.git", _oid(lost)).unlink()  # the source lost this object
    git.lfs_action_auth = False  # git-lfs asks askpass for the transfer credentials
    job = _job(p, register_git_server(p, git), ["t1"], tags=True)

    status, results = _sync(p, job)
    assert status == "partial"
    for ref in ("refs/heads/kept", "refs/tags/v-kept", "refs/heads/no-lfs"):
        assert results["t1", ref]["status"] == "success", ref
    for ref in (
        "refs/heads/refused",
        "refs/heads/also-refused",
        "refs/heads/on-refused",
        "refs/tags/v-refused",
        "refs/heads/merged",
        *(f"refs/heads/many-{n}" for n in range(6)),
    ):
        up = results["t1", ref]
        assert (up["status"], up["reason_code"]) == ("failed", "LFS_ERROR"), ref
        assert up["message"].startswith("LFS upload failed"), ref
    down = results["t1", "refs/heads/lost"]
    assert (down["status"], down["reason_code"]) == ("failed", "LFS_ERROR")
    assert down["message"].startswith("LFS objects unavailable from the source (1 in this run")
    assert set(git.refs("t1.git")) == {"refs/heads/kept", "refs/tags/v-kept", "refs/heads/no-lfs"}
    assert git.lfs_object("t1.git", _oid(kept)).read_bytes() == kept
    # The transfers asked for the credential at the object address (401, then Basic).
    users = {user for path, user in git.requests if path.startswith("/lfs-objects/")}
    assert users == {None, "syncer"}


def test_empty_lfs_objects_need_no_transfer_req_exe_05(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """git-lfs has every empty object without storing it: a pointer of size 0 must not
    count as an object the source failed to provide."""
    p, git = platform, git_server
    for name in ("src", "t1"):
        git.create_repo(name)
    empty = f"version https://git-lfs.github.com/spec/v1\noid sha256:{_oid(b'')}\nsize 0\n"
    c1 = git.commit_with_lfs("src.git", "c1", {"a.bin": A}, plain={"empty.bin": empty})
    only_empty = git.commit_with_lfs("src.git", "c2", {}, plain={"empty.bin": empty})
    git.set_refs("src.git", {"refs/heads/main": c1, "refs/heads/only-empty": only_empty})
    job = _job(p, register_git_server(p, git), ["t1"])

    status, results = _sync(p, job)
    assert status == "succeeded", results
    assert _uploads(git, "t1.git") == [_oid(A)]
