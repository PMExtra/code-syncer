"""Awkward but real situations a sync must survive without manual repair."""

from __future__ import annotations

import subprocess
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import RemoteSpec, RunResultReport
from code_syncer.server.models import Run
from code_syncer.worker.executor import RunExecutor
from code_syncer.worker.git import GitError
from tests.integration.conftest import Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer


def _job(
    p: Platform, git: GitHttpServer, refs: dict[str, str], *, prune: bool = True, **extra: Any
) -> dict[str, Any]:
    git.set_refs("src.git", refs)
    setup = register_git_server(p, git)
    job: dict[str, Any] = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "d", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "prune": prune}],
            **extra,
        },
        expect=201,
    )["job"]
    return job


def _repos(git: GitHttpServer) -> str:
    git.create_repo("src")
    git.create_repo("dst")
    return git.commit("src.git", "c1")


def _sync(p: Platform, job_id: str) -> dict[str, Any]:
    run_id = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    run: dict[str, Any] = p.api.get(p.t(f"/runs/{run_id}"))
    return run


def _results(p: Platform, run_id: str) -> dict[str, dict[str, Any]]:
    items = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    return {r["target_ref"]: r for r in items}


def test_branch_replaced_by_a_namespace_of_the_same_name(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-EXE-01: ``release`` becoming ``release/1.0`` (and back) needs no cache repair."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1, "refs/heads/release": c1})
    assert _sync(p, job["id"])["status"] == "succeeded"

    git.git("src.git", "update-ref", "-d", "refs/heads/release")
    git.set_ref("src.git", "refs/heads/release/1.0", c1)
    run = _sync(p, job["id"])
    assert run["status"] == "succeeded", run
    assert set(git.refs("dst.git")) == {"refs/heads/main", "refs/heads/release/1.0"}

    git.git("src.git", "update-ref", "-d", "refs/heads/release/1.0")
    git.set_ref("src.git", "refs/heads/release", c1)
    run = _sync(p, job["id"])
    assert run["status"] == "succeeded", run
    assert set(git.refs("dst.git")) == {"refs/heads/main", "refs/heads/release"}


def test_ref_name_that_is_not_utf8_fails_alone(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-EXE-01: one undecodable ref name does not stop the other refs."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1})
    # GBK bytes, written through git: no file name can carry them on Windows, and
    # reftable repositories keep no ref files at all.
    subprocess.run(
        ["git", "-C", str(git.root / "src.git"), "update-ref", "--stdin"],
        input=b"update refs/heads/\xd6\xd0\xce\xc4 " + c1.encode() + b"\n",
        check=True,
    )

    run = _sync(p, job["id"])
    assert run["status"] == "partial", run
    res = _results(p, run["id"])
    assert res["refs/heads/main"]["status"] == "success"
    bad = res[r"refs/heads/\xd6\xd0\xce\xc4"]
    assert (bad["status"], bad["reason_code"]) == ("failed", "INVALID_REF_NAME")
    assert set(git.refs("dst.git")) == {"refs/heads/main"}


def test_full_run_with_nothing_planned_marks_vanished_refs_invalid(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-AUD-08, ADR-0017: without prune the plan is empty, the state still settles."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/a": c1}, prune=False)
    assert _sync(p, job["id"])["status"] == "succeeded"

    git.git("src.git", "update-ref", "-d", "refs/heads/a")
    run = _sync(p, job["id"])
    assert run["status"] == "succeeded" and _results(p, run["id"]) == {}
    states = p.api.get(p.t(f"/jobs/{job['id']}/refs"))["items"]
    assert [(s["target_ref"], s["status"]) for s in states] == [("refs/heads/a", "invalid")]


def test_rejected_batch_sync_queues_nothing(platform: Platform, git_server: GitHttpServer) -> None:
    """REQ-TRG-01: a batch that is refused must not leave some of its runs behind."""
    p, git = platform, git_server
    c1 = _repos(git)
    enabled = _job(p, git, {"refs/heads/main": c1})
    disabled = p.api.post(
        p.t("/jobs"),
        {
            "name": "off",
            "enabled": False,
            "remotes": [
                {k: r[k] for k in ("name", "role", "git_server_id", "repo_path", "credential_id")}
                for r in enabled["remotes"]
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]

    r = p.api.post(p.t("/sync"), {"job_ids": [enabled["id"], disabled["id"]]}, expect=409)
    assert r["error_code"] == "JOB_DISABLED"
    assert p.api.get(p.t("/runs"))["items"] == []
    assert p.agent.run_once() == 0


def test_change_history_is_paged(platform: Platform, git_server: GitHttpServer) -> None:
    """REQ-AUD-03, design §16.3: change history uses cursor pagination."""
    p, git = platform, git_server
    c1 = _repos(git)
    refs = {f"refs/heads/b{i}": c1 for i in range(5)}
    job = _job(p, git, refs)
    assert _sync(p, job["id"])["status"] == "succeeded"

    seen: list[str] = []
    cursor = None
    for _ in range(4):
        page = p.api.get(
            p.t("/changes"), params={"limit": 2, **({"cursor": cursor} if cursor else {})}
        )
        seen += [c["target_ref"] for c in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(refs) and cursor is None
    p.api.get(p.t("/changes"), params={"cursor": "garbage"}, expect=422)


def test_source_ref_deleted_between_listing_and_fetch(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-01: a ref that vanishes mid-run does not fail the other refs."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1, "refs/heads/tmp-ci": c1})
    listed = RunExecutor._ls_remote
    calls = 0

    def list_then_delete(self: RunExecutor, remote: RemoteSpec) -> dict[str, str]:
        nonlocal calls
        refs = listed(self, remote)
        if remote.role == "source":
            calls += 1
            if calls == 1:
                git.git("src.git", "update-ref", "-d", "refs/heads/tmp-ci")
        return refs

    monkeypatch.setattr(RunExecutor, "_ls_remote", list_then_delete)
    run = _sync(p, job["id"])
    assert run["status"] == "succeeded", run
    assert calls == 2
    assert set(git.refs("dst.git")) == {"refs/heads/main"}


def test_unreachable_target_retries_the_whole_scope(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-03, design §9.4: a target-level failure repeats the run's own scope."""
    p, git = platform, git_server
    c1 = _repos(git)
    git.create_repo("dst2")
    git.set_refs("src.git", {"refs/heads/main": c1})
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "d", "target", "dst.git"),
                remote(setup, "d2", "target", "dst2.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "prune": True}],
        },
        expect=201,
    )["job"]
    listed = RunExecutor._ls_remote

    def d2_is_down(self: RunExecutor, remote: RemoteSpec) -> dict[str, str]:
        if remote.name == "d2":
            raise GitError(ErrorCode.NETWORK_ERROR, "connection refused")
        return listed(self, remote)

    monkeypatch.setattr(RunExecutor, "_ls_remote", d2_is_down)
    run = _sync(p, job["id"])
    assert run["status"] == "partial", run
    queued = [r for r in p.api.get(p.t("/runs"))["items"] if r["status"] == "queued"]
    assert len(queued) == 1 and queued[0]["scope"] is None  # whole job, not a ref list


def test_trigger_never_widens_a_run_that_is_already_executing(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-TRG-05: only a queued run takes merges; a claimed one keeps its scope."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1})
    sync = p.t(f"/jobs/{job['id']}/sync")
    first = p.api.post(sync, {"refs": ["refs/heads/main"]}, expect=202)["run_id"]
    merged = p.api.post(sync, {"refs": ["refs/heads/x"]}, expect=202)
    assert merged == {"run_id": first, "merged": True}
    with p.app.state.sessionmaker() as db:  # a worker claims it
        db.execute(update(Run).where(Run.id == first).values(status="running"))
        db.commit()

    second = p.api.post(sync, {}, expect=202)
    assert second["run_id"] != first and not second["merged"]
    runs = {r["id"]: r for r in p.api.get(p.t("/runs"))["items"]}
    assert runs[first]["scope"] == ["refs/heads/main", "refs/heads/x"]
    assert runs[second["run_id"]]["scope"] is None


def test_source_that_keeps_changing_fails_retryably(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-03: giving up on a churning source queues a retry, attributed to it."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1})

    def always_vanishes(self: RunExecutor, refs: list[str], source: dict[str, str]) -> Any:
        raise self.git.error("fatal: couldn't find remote ref refs/heads/x", limit=2000)

    monkeypatch.setattr(RunExecutor, "_fetch", always_vanishes)
    run = _sync(p, job["id"])
    assert (run["status"], run["error_code"]) == ("failed", "NETWORK_ERROR"), run
    assert [r["status"] for r in p.api.get(p.t("/runs"))["items"]].count("queued") == 1


def test_canceled_run_whose_worker_vanishes_is_not_retried(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-EXE-03, REQ-NFR-02: a lease expiring after a cancel request ends the run
    as canceled, without a retry (design §9.3)."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1})
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert [s.run_id for s in p.agent.client.claim(1)] == [run_id]

    p.api.post(p.t(f"/runs/{run_id}/cancel"), expect=202)
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "running"  # only requested so far
    # The worker never reports: its lease runs out.
    with p.app.state.sessionmaker() as db:
        db.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        db.commit()
    p.app.state.background.tick()

    run = p.api.get(p.t(f"/runs/{run_id}"))
    assert (run["status"], run["error_code"]) == ("canceled", "CANCELED"), run
    assert [r["id"] for r in p.api.get(p.t("/runs"))["items"]] == [run_id]  # no retry queued
    assert git.refs("dst.git") == {}


def test_stopped_worker_report_after_a_cancel_request_is_not_retried(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-EXE-03, REQ-NFR-02: a worker stopping mid-run reports LEASE_EXPIRED; when the
    user had asked to cancel, the run ends canceled without a retry (design §9.3)."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1})
    stopped = RunResultReport(
        lease_token="", error_code=ErrorCode.LEASE_EXPIRED, error_message="worker stopped"
    )
    for cancel, expected, retries in ((False, "failed", 1), (True, "canceled", 0)):
        run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
        [spec] = p.agent.client.claim(1)
        if cancel:
            p.api.post(p.t(f"/runs/{run_id}/cancel"), expect=202)
        p.agent.client.report(run_id, stopped.model_copy(update={"lease_token": spec.lease_token}))
        run = p.api.get(p.t(f"/runs/{run_id}"))
        assert run["status"] == expected, run
        queued = [r for r in p.api.get(p.t("/runs"))["items"] if r["status"] == "queued"]
        assert len(queued) == retries
        for r in queued:  # out of the way of the next round
            p.api.post(p.t(f"/runs/{r['id']}/cancel"), expect=202)


def test_running_run_is_canceled_through_its_lease_req_exe_03(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-03: canceling an executing run reaches the worker in its lease renewal;
    the worker stops its git work and the run ends canceled, without a retry (§9.3)."""
    p, git = platform, git_server
    c1 = _repos(git)
    job = _job(p, git, {"refs/heads/main": c1})
    monkeypatch.setattr(p.settings, "lease_seconds", 3)  # the worker renews every second
    pushing = threading.Event()
    released = threading.Event()  # set by the cancel, never by the test
    pushed = RunExecutor._push

    def push_until_canceled(self: RunExecutor, remote: RemoteSpec, items: Any) -> None:
        pushing.set()
        if self.git.control.cancel.wait(15):
            released.set()
        pushed(self, remote, items)  # its git call sees the cancel and stops

    monkeypatch.setattr(RunExecutor, "_push", push_until_canceled)
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    ran: list[int] = []
    worker = threading.Thread(target=lambda: ran.append(p.agent.run_once()), daemon=True)
    worker.start()
    try:
        assert pushing.wait(15)
        assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "running"
        p.api.post(p.t(f"/runs/{run_id}/cancel"), expect=202)
    finally:
        worker.join(15)  # not left running into the fixtures' teardown
    assert not worker.is_alive() and ran == [1]
    assert released.is_set()  # the lease renewal delivered the cancel

    run = p.api.get(p.t(f"/runs/{run_id}"))
    assert (run["status"], run["error_code"]) == ("canceled", "CANCELED"), run
    assert [r["id"] for r in p.api.get(p.t("/runs"))["items"]] == [run_id]  # no retry queued
    assert git.refs("dst.git") == {}
