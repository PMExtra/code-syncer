"""Run queue under load and failure: claiming, merging, retry streaks (design §9).

Covers the M1 leftovers fixed in M2 slice S1. Every test here also runs on PostgreSQL
(TEST_DATABASE_URL), where row locks are real.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.exc import InterfaceError, OperationalError

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import RunSpec
from code_syncer.server.models import JobConfigRevision, Run, RunTrigger, SyncJob, Worker
from code_syncer.server.services import runs as run_service
from code_syncer.worker.client import WorkerClient
from tests.integration.conftest import GIT_USER, TOKEN, Platform
from tests.integration.git_server import GitHttpServer


class Zones:
    """Two zones on the same test git server: ``near`` and ``far``."""

    def __init__(self, p: Platform, git: GitHttpServer) -> None:
        self.p = p
        self.zone: dict[str, str] = {}
        self.server: dict[str, str] = {}
        self.cred: dict[str, str] = {}
        for name in ("near", "far"):
            zone = p.api.post("/api/v1/admin/zones", {"name": name}, expect=201)
            server = p.api.post(
                "/api/v1/admin/git-servers",
                {
                    "name": f"{name}-git",
                    "provider": "generic",
                    "http_url": git.url,
                    "zone_id": zone["id"],
                    "ca_bundle": git.ca_pem,
                    "default_access": "write",
                },
                expect=201,
            )
            cred = p.api.post(
                p.t("/credentials"),
                {
                    "name": f"{name}-token",
                    "git_server_id": server["id"],
                    "kind": "token",
                    "username": GIT_USER,
                    "secret": TOKEN,
                },
                expect=201,
            )
            self.zone[name], self.server[name], self.cred[name] = (
                zone["id"],
                server["id"],
                cred["id"],
            )

    def job(self, name: str, zone: str = "near", rules: list[Any] | None = None) -> str:
        access = {"git_server_id": self.server[zone], "credential_id": self.cred[zone]}
        job = self.p.api.post(
            self.p.t("/jobs"),
            {
                "name": name,
                "remotes": [
                    {**access, "name": "s", "role": "source", "repo_path": "src.git"},
                    {**access, "name": "d", "role": "target", "repo_path": "dst.git"},
                ],
                "rules": rules or [{"source_pattern": "refs/heads/*"}],
            },
            expect=201,
        )
        job_id: str = job["job"]["id"]
        return job_id

    def sync(self, job_id: str, refs: list[str] | None = None) -> str:
        body = {} if refs is None else {"refs": refs}
        run_id: str = self.p.api.post(self.p.t(f"/jobs/{job_id}/sync"), body, expect=202)["run_id"]
        return run_id

    def worker(self, name: str, zone: str) -> WorkerClient:
        created = self.p.api.post(
            "/api/v1/admin/workers", {"name": name, "zone_ids": [self.zone[zone]]}, expect=201
        )
        return WorkerClient("http://testserver", created["token"], http=TestClient(self.p.app))


@pytest.fixture
def zones(platform: Platform, git_server: GitHttpServer) -> Zones:
    git_server.create_repo("src")
    git_server.create_repo("dst")
    git_server.set_ref("src.git", "refs/heads/main", git_server.commit("src.git", "c1"))
    return Zones(platform, git_server)


def _status(p: Platform) -> dict[str, tuple[str, str | None]]:
    return {r["id"]: (r["status"], r["error_code"]) for r in p.api.get(p.t("/runs"))["items"]}


@contextmanager
def _counting_queries(p: Platform) -> Iterator[list[str]]:
    statements: list[str] = []

    def count(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    engine = p.app.state.engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", count)


# ---- claiming (M1 leftovers 1, 2 and 10) ------------------------------------------


def test_claim_walks_pages_past_runs_it_cannot_take(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-04, design §9.3: far-zone runs at the head span several pages."""
    monkeypatch.setattr(run_service, "CLAIM_PAGE", 2)
    far = [zones.sync(zones.job(f"far{i}", "far")) for i in range(5)]
    near = zones.sync(zones.job("near0"))
    worker = zones.worker("near-worker", "near")
    assert [s.run_id for s in worker.claim(4)] == [near]
    assert {_status(platform)[r] for r in far} == {("queued", None)}


def test_claim_cost_does_not_grow_with_runs_it_cannot_take(
    platform: Platform, zones: Zones
) -> None:
    """M1 leftover 1: candidates are loaded per chunk, not queried one by one."""
    worker = zones.worker("near-worker", "near")
    counts = []
    for batch in range(2):
        for i in range(3 if batch == 0 else 6):  # 3, then 9 in all: one chunk
            zones.sync(zones.job(f"far{batch}-{i}", "far"))
        with _counting_queries(platform) as statements:
            assert worker.claim(1) == []
        counts.append(len(statements))
    assert counts[0] == counts[1], counts


def test_broken_run_is_failed_instead_of_blocking_the_queue(
    platform: Platform, zones: Zones
) -> None:
    """M1 leftover 2, design §9.3: a run that breaks claiming must not stay at the head."""
    broken_job, good_job = zones.job("broken"), zones.job("good")
    broken, good = zones.sync(broken_job), zones.sync(good_job)
    with platform.app.state.sessionmaker() as db:
        job = db.get(SyncJob, broken_job)
        assert job is not None
        db.execute(
            update(JobConfigRevision)
            .where(JobConfigRevision.id == job.current_revision_id)
            .values(snapshot={"remotes": [{"enabled": True}]})  # no git_server_id
        )
        db.commit()

    assert [s.run_id for s in platform.agent.client.claim(2)] == [good]
    assert _status(platform)[broken] == ("failed", ErrorCode.INTERNAL_ERROR)
    detail = platform.api.get(platform.t(f"/runs/{broken}"))
    assert detail["error_message"].startswith("cannot claim run: KeyError")
    assert platform.api.get(platform.t(f"/jobs/{broken_job}"))["health"] == "failing"
    assert platform.agent.client.claim(2) == []  # and later claims do not fail either


def test_failure_on_a_later_candidate_keeps_the_earlier_claims(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-NFR-02: a run already claimed must reach its worker, or it would sit running."""
    first, second = zones.sync(zones.job("j1")), zones.sync(zones.job("j2"))
    claim_one = run_service._claim_one

    def second_fails(db: Any, worker: Any, candidate: Any, *rest: Any) -> RunSpec | None:
        if candidate.run_id == second:
            raise RuntimeError("database went away")
        return claim_one(db, worker, candidate, *rest)

    monkeypatch.setattr(run_service, "_claim_one", second_fails)
    assert [s.run_id for s in platform.agent.client.claim(2)] == [first]
    status = _status(platform)
    assert status[first] == ("running", None)
    assert status[second] == ("failed", ErrorCode.INTERNAL_ERROR)


def test_unclaimable_run_is_marked_failed_even_if_completing_it_fails(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = zones.sync(zones.job("j"))

    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("broken")

    monkeypatch.setattr(run_service, "_claim_one", broken)
    monkeypatch.setattr(run_service, "complete", broken)
    assert platform.agent.client.claim(1) == []
    assert _status(platform)[run_id] == ("failed", ErrorCode.INTERNAL_ERROR)


def test_claim_reads_context_a_chunk_at_a_time(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker with room for one run does not load a whole page of snapshots."""
    for i in range(15):
        zones.sync(zones.job(f"j{i}"))
    sizes: list[int] = []
    load = run_service.ClaimContext.load.__func__  # type: ignore[attr-defined]

    def recording(cls: Any, db: Any, job_ids: set[str]) -> Any:
        sizes.append(len(job_ids))
        return load(cls, db, job_ids)

    monkeypatch.setattr(run_service.ClaimContext, "load", classmethod(recording))
    assert len(platform.agent.client.claim(1)) == 1
    assert sizes == [run_service.CLAIM_CHUNK_MIN]


def test_database_error_leaves_runs_queued(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locked or lost database is not the run's fault: nothing is failed for it."""
    first, second = zones.sync(zones.job("j1")), zones.sync(zones.job("j2"))
    claim_one = run_service._claim_one
    locked: Exception = OperationalError("UPDATE runs", {}, Exception("database is locked"))

    def second_hits_a_lock(db: Any, worker: Any, candidate: Any, *rest: Any) -> RunSpec | None:
        if candidate.run_id == second:
            raise locked
        return claim_one(db, worker, candidate, *rest)

    monkeypatch.setattr(run_service, "_claim_one", second_hits_a_lock)
    assert [s.run_id for s in platform.agent.client.claim(2)] == [first]
    assert _status(platform)[second] == ("queued", None)

    # With nothing claimed yet, the error reaches the worker, which tries again later.
    with platform.app.state.sessionmaker() as db:
        worker = db.scalars(select(Worker).where(Worker.builtin.is_(True))).one()
        state = platform.app.state
        with pytest.raises(OperationalError):
            run_service.claim(db, worker, 2, state.settings, state.vault, state.run_logs)
        # A lost connection reported as another DBAPI error is treated the same.
        locked = InterfaceError("SELECT", {}, Exception("closed"), connection_invalidated=True)
        with pytest.raises(InterfaceError):
            run_service.claim(db, worker, 2, state.settings, state.vault, state.run_logs)
    assert _status(platform)[second] == ("queued", None)


def test_claim_uses_a_revision_saved_after_the_page_was_read(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-EXE-01: the run executes the configuration current when it is claimed."""
    job_id = zones.job("j")
    zones.sync(job_id)
    load = run_service.ClaimContext.load.__func__  # type: ignore[attr-defined]
    saved: list[bool] = []

    def then_someone_saves(cls: Any, db: Any, candidates: list[Any]) -> Any:
        context = load(cls, db, candidates)
        if not saved:
            saved.append(True)
            with platform.app.state.sessionmaker() as other:
                job = other.get(SyncJob, job_id)
                assert job is not None
                current = other.get(JobConfigRevision, job.current_revision_id)
                assert current is not None
                newer = JobConfigRevision(
                    job_id=job_id,
                    number=current.number + 1,
                    content_hash="x" * 64,
                    snapshot={**current.snapshot, "timeout_seconds": 777},
                )
                other.add(newer)
                other.flush()
                job.current_revision_id = newer.id
                other.commit()
        return context

    monkeypatch.setattr(run_service.ClaimContext, "load", classmethod(then_someone_saves))
    [spec] = platform.agent.client.claim(1)
    assert (spec.revision, spec.timeout_seconds) == (2, 777)


def _together(count: int, action: Callable[[int], Any]) -> list[Any]:
    """Run ``action(i)`` in ``count`` threads released at the same moment."""
    barrier = threading.Barrier(count)
    results: list[Any] = [None] * count
    errors: list[BaseException] = []

    def body(i: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[i] = action(i)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=body, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    return results


def test_concurrent_triggers_merge_without_losing_a_scope(platform: Platform, zones: Zones) -> None:
    """REQ-TRG-05, design §9.2: the queued run is locked while a trigger merges into it."""
    job_id = zones.job("j")
    refs = [f"refs/heads/b{i}" for i in range(8)]

    def trigger(i: int) -> str:
        with platform.app.state.sessionmaker() as db:
            job = db.get(SyncJob, job_id)
            assert job is not None
            run, _ = run_service.trigger(db, job, "manual", refs=[refs[i]])
            db.commit()
            return run.id

    run_ids = set(_together(len(refs), trigger))
    assert len(run_ids) == 1
    with platform.app.state.sessionmaker() as db:
        run = db.get(Run, run_ids.pop())
        assert run is not None and run.status == "queued" and run.scope == sorted(refs)
        triggers = db.scalars(select(RunTrigger).where(RunTrigger.run_id == run.id)).all()
        assert len(triggers) == len(refs)


def test_concurrent_claims_start_a_job_once(platform: Platform, zones: Zones) -> None:
    """ADR-0006: one running run per job, however many workers ask at once."""
    run_id = zones.sync(zones.job("j"))
    workers = [zones.worker(f"w{i}", "near") for i in range(4)]
    claimed = _together(len(workers), lambda i: workers[i].claim(1))
    assert [s.run_id for specs in claimed for s in specs] == [run_id]


# ---- retry and triggers (M1 leftovers 3, 4 and 5) ---------------------------------


def test_manual_trigger_skips_a_retrys_backoff(platform: Platform, zones: Zones) -> None:
    """Design §9.2: a person asking now does not wait out the retry delay; polls do."""
    job_id = zones.job("j")
    with platform.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        retry, _ = run_service.trigger(db, job, "retry", delay_seconds=3600)
        run_service.trigger(db, job, "poll")
        db.commit()
        delayed = retry.not_before
        assert delayed is not None and delayed > datetime.now(UTC) + timedelta(minutes=50)
    assert platform.agent.run_once() == 0  # the poll trigger kept the backoff

    out = platform.api.post(platform.t(f"/jobs/{job_id}/sync"), {}, expect=202)
    assert out == {"run_id": retry.id, "merged": True}
    assert platform.agent.run_once() == 1


def test_permanent_failures_end_the_retry_streak(
    platform: Platform, zones: Zones, git_server: GitHttpServer
) -> None:
    """M1 leftover 3, design §9.4: a partial run of rejected refs resets retry_attempt."""
    git = git_server
    c1 = git.refs("src.git")["refs/heads/main"]
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c2", c1))
    git.set_ref("src.git", "refs/heads/dev", c1)
    git.set_ref("dst.git", "refs/heads/main", git.commit("dst.git", "unrelated"))
    job_id = zones.job("j")
    with platform.app.state.sessionmaker() as db:
        db.execute(update(SyncJob).where(SyncJob.id == job_id).values(retry_attempt=3))
        db.commit()

    run_id = zones.sync(job_id)
    assert platform.agent.run_once() == 1
    assert _status(platform) == {run_id: ("partial", None)}  # no retry queued
    with platform.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None and (job.health, job.retry_attempt) == ("failing", 0)


def test_dry_run_leaves_the_source_fingerprint_alone(platform: Platform, zones: Zones) -> None:
    """M1 leftover 5, design §9.5: polling must still see what a dry run looked at."""
    job_id = zones.job("j")
    with platform.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        dry = Run(job_id=job.id, team_id=job.team_id, dry_run=True)
        db.add(dry)
        db.commit()
        dry_id = dry.id
    assert platform.agent.run_once() == 1
    assert _status(platform)[dry_id] == ("succeeded", None)
    with platform.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None and job.source_fingerprint is None

    zones.sync(job_id)
    assert platform.agent.run_once() == 1
    with platform.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None and job.source_fingerprint is not None


@pytest.mark.parametrize("end", ["deny", "unclaimable"])
def test_ending_a_queued_run_waits_for_a_job_save_req_exe_01(
    platform: Platform, zones: Zones, end: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Design §9.3: claiming ends a queued run (policy denial, or a run that breaks
    claiming) by locking the job before the run, as saving, disabling or deleting the
    job does; the other order deadlocks with them on PostgreSQL."""
    job_id = zones.job("j")
    run_id = zones.sync(job_id)
    errors: list[BaseException] = []
    settings = platform.settings

    def end_run() -> None:
        try:
            with platform.app.state.sessionmaker() as db:
                if end == "deny":
                    run_service._deny(db, run_id, job_id, [], settings)
                else:  # catches what goes wrong and logs it: see caplog below
                    run_service._fail_unclaimable(db, run_id, job_id, KeyError("x"), settings)
        except BaseException as exc:
            errors.append(exc)

    with platform.app.state.sessionmaker() as saving:  # disabling the job, say
        job = saving.get(SyncJob, job_id)
        assert job is not None
        job.version += 1
        saving.flush()  # the job row is locked now
        ending = threading.Thread(target=end_run)
        ending.start()
        try:
            time.sleep(1)  # until it waits for a lock
            run_service.cancel_queued_runs(saving, job, "job disabled")
            saving.commit()
        finally:
            saving.rollback()
            ending.join(timeout=30)
    assert not ending.is_alive() and not errors, errors
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert _status(platform)[run_id] == ("canceled", ErrorCode.CANCELED)


def test_run_whose_spec_cannot_be_built_is_failed_req_exe_01(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design §9.3: the claim is rolled back and the run ended as unclaimable, the job
    locked before the run; the queue moves on."""
    broken_job, good_job = zones.job("broken"), zones.job("good")
    broken, good = zones.sync(broken_job), zones.sync(good_job)
    build_spec = run_service._build_spec

    def broken_spec(db: Any, run: Run, *rest: Any) -> RunSpec:
        if run.id == broken:
            raise ValueError("no spec for you")
        return build_spec(db, run, *rest)

    monkeypatch.setattr(run_service, "_build_spec", broken_spec)
    assert [s.run_id for s in platform.agent.client.claim(2)] == [good]
    assert _status(platform)[broken] == ("failed", ErrorCode.INTERNAL_ERROR)
    detail = platform.api.get(platform.t(f"/runs/{broken}"))
    assert detail["error_message"] == "cannot claim run: ValueError: no spec for you"
    assert detail["worker_id"] is None  # the claim was rolled back
