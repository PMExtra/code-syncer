"""M1 acceptance (requirements §7.1, items 2–7) against a real HTTPS git server."""

from __future__ import annotations

import gzip
import time
from typing import Any

import pytest
from sqlalchemy import select

from code_syncer.server.models import Base
from code_syncer.worker.client import WorkerClient
from code_syncer.worker.executor import RunExecutor
from tests.integration.conftest import (
    TOKEN,
    Platform,
    SyncSetup,
    register_git_server,
    remote,
)
from tests.integration.git_server import GitHttpServer


def _seed(git: GitHttpServer) -> dict[str, str]:
    """Source and two targets with known divergences."""
    for name in ("src", "t1", "t2"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    c2 = git.commit("src.git", "c2", c1)
    dev = git.commit("src.git", "dev", c1)
    rel = git.commit("src.git", "rel", c2)
    git.set_ref("src.git", "refs/heads/main", c2)
    git.set_ref("src.git", "refs/heads/develop", dev)
    git.set_ref("src.git", "refs/heads/release/1.0", rel)
    git.set_ref("src.git", "refs/heads/tmp-wip", c1)
    v1 = git.tag("src.git", "v1", c1)

    # t1: main behind (fast-forward), develop identical (noop), stale branches.
    git.commit("t1.git", "c1")
    git.set_ref("t1.git", "refs/heads/main", c1)
    git.commit("t1.git", "dev", c1)
    git.set_ref("t1.git", "refs/heads/develop", dev)
    git.set_ref("t1.git", "refs/heads/gone", c1)  # pruned
    git.set_ref("t1.git", "refs/heads/tmp-keep", c1)  # excluded: kept
    git.set_ref("t1.git", "refs/heads/stable", c1)  # produced by another rule: kept

    # t2: main diverged (non-fast-forward, rejected); everything else is created.
    other = git.commit("t2.git", "diverged")
    git.set_ref("t2.git", "refs/heads/main", other)
    return {"c1": c1, "c2": c2, "dev": dev, "rel": rel, "v1": v1, "other": other}


def _job(setup: SyncSetup, **overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "name": "mirror-src",
        "remotes": [
            remote(setup, "source", "source", "src.git"),
            remote(setup, "t1", "target", "t1.git"),
            remote(setup, "t2", "target", "t2.git"),
        ],
        "rules": [
            {"source_pattern": "refs/heads/*", "excludes": ["refs/heads/tmp-*"], "prune": True},
            {"source_pattern": "refs/tags/*"},
            {
                "source_pattern": "refs/heads/develop",
                "target_pattern": "refs/heads/stable",
                "targets": ["t1"],
            },
        ],
    }
    job.update(overrides)
    return job


def _results(p: Platform, run_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    items = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    return {(r["target_remote_id"], r["target_ref"]): r for r in items}


def test_m1_sync_end_to_end(platform: Platform, git_server: GitHttpServer) -> None:
    """REQ-JOB-01 REQ-RULE-02/03/04 REQ-EXE-01/02 REQ-AUD-01/02/05 REQ-TRG-01."""
    p, git = platform, git_server
    shas = _seed(git)
    setup = register_git_server(p, git)

    saved = p.api.post(p.t("/jobs"), _job(setup), expect=201)
    job = saved["job"]
    assert saved["revision_created"] and job["current_revision"] == 1
    remote_ids = {e["name"]: e["id"] for e in job["remotes"]}
    rule_ids = [r["id"] for r in job["rules"]]

    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    run = p.api.get(p.t(f"/runs/{run_id}"))
    assert run["status"] == "partial", run
    assert run["config_revision"] == 1
    assert [t["type"] for t in run["triggers"]] == ["manual"]

    res = _results(p, run_id)
    t1, t2 = remote_ids["t1"], remote_ids["t2"]
    # M1 #3: create / fast-forward update / noop.
    assert res[(t1, "refs/heads/main")]["action"] == "update"
    assert res[(t1, "refs/heads/main")]["status"] == "success"
    assert res[(t1, "refs/heads/develop")]["action"] == "noop"
    assert res[(t1, "refs/heads/release/1.0")]["action"] == "create"
    assert res[(t1, "refs/tags/v1")]["action"] == "create"
    # Non-fast-forward with reject: only that ref fails; the rest of t2 succeeds.
    bad = res[(t2, "refs/heads/main")]
    assert (bad["status"], bad["reason_code"]) == ("failed", "NON_FAST_FORWARD")
    assert res[(t2, "refs/heads/release/1.0")]["status"] == "success"
    failed = [r for r in res.values() if r["status"] == "failed"]
    assert failed == [bad]
    # M1 #4: prune deletes "gone" but not excluded or otherwise-produced refs.
    assert res[(t1, "refs/heads/gone")]["action"] == "delete"
    assert (t1, "refs/heads/tmp-keep") not in res
    assert res[(t1, "refs/heads/stable")]["rule_key"] == rule_ids[2]
    assert res[(t1, "refs/heads/stable")]["action"] == "update"
    assert (t2, "refs/heads/stable") not in res
    # M1 #5: every result points at a rule of revision 1.
    assert {r["rule_key"] for r in res.values()} <= set(rule_ids)

    t1_refs = git.refs("t1.git")
    assert t1_refs["refs/heads/main"] == shas["c2"]
    assert t1_refs["refs/heads/release/1.0"] == shas["rel"]
    assert t1_refs["refs/tags/v1"] == shas["v1"]
    assert "refs/heads/gone" not in t1_refs
    assert "refs/heads/tmp-keep" in t1_refs and "refs/heads/tmp-wip" not in t1_refs
    assert t1_refs["refs/heads/stable"] == shas["dev"]
    assert git.refs("t2.git")["refs/heads/main"] == shas["other"]

    # Change history only lists real changes.
    changes = p.api.get(p.t(f"/changes?job_id={job['id']}"))["items"]
    assert {c["action"] for c in changes} <= {"create", "update", "force_update", "delete"}
    assert any(c["target_ref"] == "refs/heads/gone" for c in changes)

    # M1 #5: saving unchanged config creates no revision; a real change does.
    same = _job(
        setup,
        remotes=[dict(e, id=remote_ids[e["name"]]) for e in _job(setup)["remotes"]],
        rules=[dict(r, id=rule_ids[i]) for i, r in enumerate(_job(setup)["rules"])],
    )
    again = p.api.put(p.t(f"/jobs/{job['id']}"), same, headers={"If-Match": '"1"'})
    assert not again["revision_created"] and again["job"]["current_revision"] == 1
    same["rules"][0]["non_ff"] = "force"
    changed = p.api.put(p.t(f"/jobs/{job['id']}"), same, headers={"If-Match": '"1"'})
    assert changed["revision_created"] and changed["job"]["current_revision"] == 2
    revs = p.api.get(p.t(f"/jobs/{job['id']}/revisions"))["items"]
    assert [r["number"] for r in revs] == [2, 1]

    # Revision 2 forces the diverged ref; the run records revision 2.
    run2 = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {"refs": ["refs/heads/main"]}, expect=202)[
        "run_id"
    ]
    p.agent.run_once()
    detail = p.api.get(p.t(f"/runs/{run2}"))
    assert detail["status"] == "succeeded" and detail["config_revision"] == 2
    res2 = _results(p, run2)
    assert res2[(t2, "refs/heads/main")]["action"] == "force_update"
    assert res2[(t1, "refs/heads/main")]["action"] == "noop"
    assert git.refs("t2.git")["refs/heads/main"] == shas["c2"]

    _assert_no_secret_leak(p)


def _assert_no_secret_leak(p: Platform) -> None:
    """M1 #7 / REQ-NFR-04: API responses, run logs and DB never hold the token."""
    for text in p.api.seen:
        assert TOKEN not in text
    logs = list(p.settings.log_dir.rglob("*.log.gz"))
    assert logs
    for path in logs:
        content = gzip.decompress(path.read_bytes()).decode()
        assert "ls-remote" in content
        assert TOKEN not in content
    # Every row of every table, on whichever database the test runs (SQLite or PostgreSQL).
    rows = 0
    with p.app.state.sessionmaker() as db:
        for table in Base.metadata.sorted_tables:
            for row in db.execute(select(table)):
                rows += 1
                dump = repr(tuple(row))
                assert TOKEN not in dump, table.name
                assert TOKEN.encode().hex() not in dump, table.name
    assert rows > 20  # the scan really saw the data


def test_m1_target_changed_during_run_is_not_overwritten(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-EXE-02: force-with-lease rejects a target changed after planning."""
    p, git = platform, git_server
    for name in ("src", "t1"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c2", c1))
    git.commit("t1.git", "c1")
    git.set_ref("t1.git", "refs/heads/main", c1)
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "lease",
            "remotes": [
                remote(setup, "source", "source", "src.git"),
                remote(setup, "t1", "target", "t1.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "non_ff": "force"}],
        },
        expect=201,
    )["job"]

    from code_syncer.worker import executor as executor_mod

    original = executor_mod.RunExecutor._push
    sneaky = git.commit("t1.git", "someone else", c1)

    def push_after_concurrent_change(self: Any, remote: Any, items: Any) -> None:
        git.set_ref("t1.git", "refs/heads/main", sneaky)
        original(self, remote, items)

    executor_mod.RunExecutor._push = push_after_concurrent_change  # type: ignore[method-assign]
    try:
        run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
        p.agent.run_once()
    finally:
        executor_mod.RunExecutor._push = original  # type: ignore[method-assign]
    res = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    assert [(r["status"], r["reason_code"]) for r in res] == [("failed", "TARGET_CHANGED")]
    assert git.refs("t1.git")["refs/heads/main"] == sneaky
    # TARGET_CHANGED is retryable: a retry run is queued for just that ref.
    runs = p.api.get(p.t(f"/runs?job_id={job['id']}"))["items"]
    assert runs[0]["status"] == "queued" and runs[0]["scope"] == ["refs/heads/main"]
    p.agent.run_once()
    assert git.refs("t1.git")["refs/heads/main"] == git.refs("src.git")["refs/heads/main"]


def test_m1_lease_expiry_reclaims_and_retries(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """M1 #6, REQ-NFR-02: a vanished worker's run fails LEASE_EXPIRED and is retried."""
    p, git = platform, git_server
    for name in ("src", "t1"):
        git.create_repo(name)
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c1"))
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "lease-expiry",
            "remotes": [
                remote(setup, "source", "source", "src.git"),
                remote(setup, "t1", "target", "t1.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]
    worker = p.api.post("/api/v1/admin/workers", {"name": "doomed"}, expect=201)
    doomed = WorkerClient("http://testserver", worker["token"], http=p.new_api().client)

    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    p.settings.lease_seconds = 1
    claimed = doomed.claim(1)  # zone-less worker cannot take it: zones must cover remotes
    assert claimed == []
    zone_id = p.api.get("/api/v1/admin/zones")["items"][0]["id"]
    worker2 = p.api.post(
        "/api/v1/admin/workers", {"name": "doomed2", "zone_ids": [zone_id]}, expect=201
    )
    doomed = WorkerClient("http://testserver", worker2["token"], http=p.new_api().client)
    assert [s.run_id for s in doomed.claim(1)] == [run_id]
    # The worker is "killed": no renewals. Once the lease lapses the reaper reclaims.
    time.sleep(1.2)
    p.app.state.background.tick()
    run = p.api.get(p.t(f"/runs/{run_id}"))
    assert (run["status"], run["error_code"]) == ("failed", "LEASE_EXPIRED")

    p.settings.lease_seconds = 90
    runs = p.api.get(p.t(f"/runs?job_id={job['id']}"))["items"]
    retry = runs[0]
    assert retry["status"] == "queued" and retry["scope"] is None
    assert [t["type"] for t in p.api.get(p.t(f"/runs/{retry['id']}"))["triggers"]] == ["retry"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{retry['id']}"))["status"] == "succeeded"
    assert git.refs("t1.git")["refs/heads/main"] == git.refs("src.git")["refs/heads/main"]


def test_retry_after_a_partial_failure_covers_only_the_failed_ref_req_exe_03(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-03, design §9.4: a retryable ref failure retries that ref, not the others."""
    p, git = platform, git_server
    for name in ("src", "t1"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c2", c1))
    git.set_ref("src.git", "refs/heads/dev", git.commit("src.git", "dev", c1))
    git.commit("t1.git", "c1")
    git.set_ref("t1.git", "refs/heads/main", c1)
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "retry-scope",
            "remotes": [
                remote(setup, "source", "source", "src.git"),
                remote(setup, "t1", "target", "t1.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "non_ff": "force"}],
        },
        expect=201,
    )["job"]
    t1 = next(e["id"] for e in job["remotes"] if e["name"] == "t1")

    original = RunExecutor._push
    sneaky = git.commit("t1.git", "someone else", c1)
    pushes = 0

    def push_after_concurrent_change(self: RunExecutor, remote: Any, items: Any) -> None:
        nonlocal pushes
        pushes += 1
        if pushes == 1:  # only the first run races with someone else
            git.set_ref("t1.git", "refs/heads/main", sneaky)
        original(self, remote, items)

    monkeypatch.setattr(RunExecutor, "_push", push_after_concurrent_change)
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "partial"
    res = _results(p, run_id)
    assert {k: (r["status"], r["reason_code"]) for k, r in res.items()} == {
        (t1, "refs/heads/main"): ("failed", "TARGET_CHANGED"),
        (t1, "refs/heads/dev"): ("success", None),
    }
    assert git.refs("t1.git")["refs/heads/main"] == sneaky

    queued = [
        r for r in p.api.get(p.t(f"/runs?job_id={job['id']}"))["items"] if r["status"] == "queued"
    ]
    assert len(queued) == 1 and queued[0]["scope"] == ["refs/heads/main"]
    retry_id = queued[0]["id"]
    assert [t["type"] for t in p.api.get(p.t(f"/runs/{retry_id}"))["triggers"]] == ["retry"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{retry_id}"))["status"] == "succeeded"
    assert {k: r["status"] for k, r in _results(p, retry_id).items()} == {
        (t1, "refs/heads/main"): "success"
    }
    src = git.refs("src.git")
    assert git.refs("t1.git") == {
        "refs/heads/main": src["refs/heads/main"],
        "refs/heads/dev": src["refs/heads/dev"],
    }
