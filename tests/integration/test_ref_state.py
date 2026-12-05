"""Per-ref history including unchanged refs, and current ref state.

REQ-AUD-02, REQ-AUD-08, ADR-0017, design §14.4.
"""

from __future__ import annotations

from typing import Any

from tests.integration.conftest import Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer


def _setup(p: Platform, git: GitHttpServer) -> tuple[str, str, dict[str, str]]:
    git.create_repo("src")
    git.create_repo("dst")
    c1 = git.commit("src.git", "c1")
    c2 = git.commit("src.git", "c2", c1)
    refs = {"refs/heads/main": c2, "refs/heads/a": c1, "refs/heads/b": c1}
    git.set_refs("src.git", refs)
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "d", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "prune": True}],
        },
        expect=201,
    )["job"]
    target = next(r["id"] for r in job["remotes"] if r["role"] == "target")
    return job["id"], target, refs


def _sync(p: Platform, job_id: str, refs: list[str] | None = None) -> str:
    body = {"refs": refs} if refs else {}
    run_id: str = p.api.post(p.t(f"/jobs/{job_id}/sync"), body, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "succeeded"
    return run_id


def _results(p: Platform, run_id: str) -> dict[str, dict[str, Any]]:
    items = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    return {r["target_ref"]: r for r in items}


def _states(p: Platform, job_id: str, **query: str) -> dict[str, dict[str, Any]]:
    items = p.api.get(p.t(f"/jobs/{job_id}/refs"), params=query)["items"]
    return {s["target_ref"]: s for s in items}


def test_unchanged_refs_recorded_and_current_state_tracked(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p, git = platform, git_server
    job_id, target, refs = _setup(p, git)

    first = _sync(p, job_id)
    created = _results(p, first)
    assert {r["action"] for r in created.values()} == {"create"}
    assert len({r["scanned_at"] for r in created.values()}) == 1  # one snapshot per run
    states = _states(p, job_id)
    assert set(states) == set(refs)
    main = states["refs/heads/main"]
    assert (main["action"], main["status"], main["target_sha"]) == (
        "create",
        "success",
        refs["refs/heads/main"],
    )
    assert main["changed_at"] == main["scanned_at"] == created["refs/heads/main"]["scanned_at"]
    assert main["target_remote_id"] == target and main["last_run_id"] == first

    # Unchanged run: every scanned ref still leaves a history row (REQ-AUD-02).
    second = _sync(p, job_id)
    unchanged = _results(p, second)
    assert set(unchanged) == set(refs)
    for ref, row in unchanged.items():
        assert row["action"] == "noop" and row["status"] == "success"
        assert row["source_sha"] == row["old_sha"] == row["new_sha"] == refs[ref]
        assert row["message"] == ""
    states = _states(p, job_id)
    main = states["refs/heads/main"]
    assert main["action"] == "noop" and main["last_run_id"] == second
    assert main["scanned_at"] == unchanged["refs/heads/main"]["scanned_at"]
    assert main["changed_at"] == created["refs/heads/main"]["scanned_at"]  # last real change

    # Source drops a branch: pruned on the target first ...
    git.git("src.git", "update-ref", "-d", "refs/heads/b")
    third = _sync(p, job_id)
    assert _results(p, third)["refs/heads/b"]["action"] == "delete"
    assert _states(p, job_id)["refs/heads/b"]["action"] == "delete"
    # ... then, no longer seen at all, it is kept and marked invalid (REQ-AUD-08).
    fourth = _sync(p, job_id)
    assert "refs/heads/b" not in _results(p, fourth)
    states = _states(p, job_id)
    assert set(states) == set(refs)
    gone = states["refs/heads/b"]
    assert gone["status"] == "invalid" and gone["last_run_id"] == fourth
    assert gone["action"] == "delete" and gone["source_ref"] == "refs/heads/b"  # last valid info
    invalid_since = gone["scanned_at"]
    assert set(_states(p, job_id, status="invalid")) == {"refs/heads/b"}
    # Later runs leave it alone, so scanned_at stays the time it went missing.
    _sync(p, job_id)
    assert _states(p, job_id)["refs/heads/b"]["scanned_at"] == invalid_since
    # History is kept separately: the earlier runs still show branch b.
    assert "refs/heads/b" in _results(p, second)

    # It comes back: an ordinary result overwrites the invalid row.
    git.set_ref("src.git", "refs/heads/b", refs["refs/heads/b"])
    back = _sync(p, job_id)
    b = _states(p, job_id)["refs/heads/b"]
    assert (b["status"], b["action"], b["last_run_id"]) == ("success", "create", back)


def test_scoped_run_updates_only_its_refs(platform: Platform, git_server: GitHttpServer) -> None:
    p, git = platform, git_server
    job_id, _, refs = _setup(p, git)
    first = _sync(p, job_id)
    scoped = _sync(p, job_id, ["refs/heads/main"])
    assert set(_results(p, scoped)) == {"refs/heads/main"}
    states = _states(p, job_id)
    assert set(states) == set(refs)
    assert states["refs/heads/a"]["status"] == "success"  # a scoped run never invalidates
    assert states["refs/heads/main"]["last_run_id"] == scoped
    assert states["refs/heads/a"]["last_run_id"] == first


def test_results_and_states_are_paged(platform: Platform, git_server: GitHttpServer) -> None:
    p, git = platform, git_server
    job_id, _, refs = _setup(p, git)
    run_id = _sync(p, job_id)

    def collect(path: str) -> list[str]:
        seen: list[str] = []
        cursor = None
        while True:
            params: dict[str, Any] = {"limit": 2}
            if cursor:
                params["cursor"] = cursor
            page = p.api.get(p.t(path), params=params)
            seen += [i["target_ref"] for i in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                return seen

    assert collect(f"/runs/{run_id}/results") == sorted(refs)
    assert collect(f"/jobs/{job_id}/refs") == sorted(refs)
    assert _states(p, job_id, status="failed") == {}
    p.api.get(p.t(f"/jobs/{job_id}/refs"), params={"cursor": "bm9wZQ=="}, expect=422)
    p.api.get(p.t("/jobs/unknown/refs"), expect=404)
