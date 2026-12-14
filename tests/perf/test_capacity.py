"""First performance round (REQ-NFR-03, design §16).

Run explicitly, once per database:

    CODE_SYNCER_PERF=1 uv run pytest tests/perf -s
    CODE_SYNCER_PERF=1 TEST_DATABASE_URL=... uv run pytest tests/perf -s

Server, built-in worker and the test Git server share one process, as in
``all-in-one``; the Git server runs ``git http-backend`` per request on the same
machine, so "network" round trips here are local subprocess round trips. Results
are written as JSON to ``CODE_SYNCER_PERF_OUT`` (default ``perf-results/``) and
summarised in ``docs/perf/``.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from code_syncer.core.protocol import ProbeReport
from code_syncer.server.models import GitServer, RefResult, RefState, Run, SyncJob, Worker, utcnow
from code_syncer.server.services import runs as run_service
from code_syncer.server.services.jobs import rules_from_snapshot
from code_syncer.server.services.probes import schedule_reconciles
from code_syncer.worker import executor
from code_syncer.worker.agent import WorkerAgent
from code_syncer.worker.client import WorkerClient
from code_syncer.worker.executor import fingerprint, make_rules
from code_syncer.worker.git import GitSession
from tests.integration.conftest import Platform, register_git_server, remote
from tests.integration.git_server import GIT_ENV, GitHttpServer

REFS = int(os.environ.get("CODE_SYNCER_PERF_REFS", "5000"))
JOBS = int(os.environ.get("CODE_SYNCER_PERF_JOBS", "1000"))
OUT = Path(os.environ.get("CODE_SYNCER_PERF_OUT", "perf-results"))
PROBE_THREADS = 4


class Meter:
    """Wall time, CPU of this process (Server + Worker + test Git server threads) and
    CPU of child processes (git on both sides), per measured step."""

    def __init__(self, p: Platform, name: str) -> None:
        self.p = p
        self.name = name
        self.results: dict[str, Any] = {"database": _dialect(p)}

    @contextmanager
    def step(self, name: str) -> Iterator[dict[str, Any]]:
        record: dict[str, Any] = {}  # the caller may add to it, also afterwards
        self.results[name] = record
        wall, cpu = time.perf_counter(), time.process_time()
        children = _child_cpu()
        yield record
        timings = {
            "wall_s": round(time.perf_counter() - wall, 3),
            "cpu_s": round(time.process_time() - cpu, 3),
            "child_cpu_s": (
                None if children is None else round((_child_cpu() or 0.0) - children, 3)
            ),
        }
        extra = dict(record)
        record.clear()
        record.update(timings, **extra)

    def write(self) -> None:
        self.results["peak_rss_mb"] = _peak_rss_mb()
        self.results["database_bytes"] = _database_bytes(self.p)
        OUT.mkdir(parents=True, exist_ok=True)
        path = OUT / f"{self.results['database']}-{self.name}.json"
        path.write_text(json.dumps(self.results, indent=2) + "\n")
        print(f"\n{path}:\n{json.dumps(self.results, indent=2)}")


def _peak_rss_mb() -> float | None:
    """Not measured on Windows, which has no ``resource`` module."""
    if sys.platform == "win32":
        return None
    import resource

    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def _child_cpu() -> float | None:
    """CPU time of finished child processes; None on Windows (not measured there)."""
    if sys.platform == "win32":
        return None
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return float(usage.ru_utime + usage.ru_stime)


def _dialect(p: Platform) -> str:
    with p.app.state.sessionmaker() as db:
        return str(db.get_bind().dialect.name)


def _database_bytes(p: Platform) -> int:
    with p.app.state.sessionmaker() as db:
        bind = db.get_bind()
        if bind.dialect.name == "postgresql":
            return int(db.scalar(text("SELECT pg_database_size(current_database())")) or 0)
        path = Path(str(bind.url.database))
        return sum(f.stat().st_size for f in path.parent.glob(path.name + "*"))


def _count(p: Platform, column: Any) -> int:
    with p.app.state.sessionmaker() as db:
        return int(db.scalar(select(func.count()).select_from(column)) or 0)


def _ms(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "n": len(samples),
        "mean_ms": round(statistics.fmean(samples) * 1000, 2),
        "p95_ms": round(ordered[int(0.95 * (len(ordered) - 1))] * 1000, 2),
        "max_ms": round(ordered[-1] * 1000, 2),
    }


def _timed(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, samples: list[float]) -> None:
    original = getattr(owner, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            samples.append(time.perf_counter() - started)

    monkeypatch.setattr(owner, name, wrapper)


def _time_git_commands(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Count and time the worker's git commands by subcommand: where a run's time goes."""
    totals: dict[str, list[Any]] = {}
    original = GitSession.run

    def run(self: GitSession, args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            return original(self, args, **kwargs)
        finally:
            entry = totals.setdefault(str(args[0]), [0, 0.0])
            entry[0] += 1
            entry[1] += time.perf_counter() - started

    monkeypatch.setattr(GitSession, "run", run)
    return totals


def _fast_import(git: GitHttpServer, repo: str, refs: dict[str, str | None], tag: str) -> None:
    """One distinct commit per ref, on top of the given parent: fast-forwards."""
    chunks = []
    for ref, parent in refs.items():
        message = f"{tag} {ref}"
        chunks.append(
            f"commit {ref}\ncommitter perf <perf@example.invalid> 1767225600 +0000\n"
            f"data {len(message)}\n{message}\n"
            + (f"from {parent}\n" if parent else "")
            + f"M 644 inline f\ndata {len(message)}\n{message}\n\n"
        )
    subprocess.run(
        ["git", "-C", str(git.root / repo), "fast-import", "--quiet"],
        input="".join(chunks).encode(),
        check=True,
        env={**os.environ, **GIT_ENV},
    )


def test_req_nfr_03_large_repository(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5000 refs, all matched, synced to 2 targets: first sync, no change, a few and
    all refs changed."""
    p, git = platform, git_server
    meter = Meter(p, "large-repository")
    meter.results["refs"] = REFS
    for name in ("src", "dst1", "dst2"):
        git.create_repo(name)
    names = [f"refs/heads/b{i:05d}" for i in range(REFS)]
    with meter.step("generate_source"):
        _fast_import(git, "src.git", dict.fromkeys(names), "c1")
    setup = register_git_server(p, git)
    job_id = p.api.post(
        p.t("/jobs"),
        {
            "name": "big",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "t1", "target", "dst1.git"),
                remote(setup, "t2", "target", "dst2.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
            "poll_interval_seconds": None,
            "reconcile_interval_seconds": None,
        },
        expect=201,
    )["job"]["id"]
    reports: list[float] = []
    _timed(monkeypatch, run_service, "report_result", reports)
    commands = _time_git_commands(monkeypatch)
    if batch := os.environ.get("CODE_SYNCER_PERF_PUSH_BATCH"):  # to compare batch sizes
        monkeypatch.setattr(executor, "PUSH_BATCH", int(batch))
    meter.results["push_batch"] = executor.PUSH_BATCH

    def sync(step: str) -> None:
        run_id = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
        results_before = _count(p, RefResult)
        commands.clear()
        with meter.step(step) as extra:
            assert p.agent.run_once() == 1
        extra["git"] = {
            name: {"n": n, "s": round(total, 3)}
            for name, (n, total) in sorted(commands.items(), key=lambda c: -c[1][1])
        }
        run = p.api.get(p.t(f"/runs/{run_id}"))
        assert run["status"] == "succeeded", run
        extra["server_report_s"] = round(reports[-1], 3)
        extra["ref_results_written"] = _count(p, RefResult) - results_before
        extra["database_bytes_after"] = _database_bytes(p)
        started = time.perf_counter()
        page = p.api.get(p.t(f"/runs/{run_id}/results"), params={"limit": 200})
        extra["results_first_page_s"] = round(time.perf_counter() - started, 3)
        assert len(page["items"]) == 200

    sync("first_sync")
    sync("no_change")
    heads = git.refs("src.git")
    _fast_import(git, "src.git", {r: heads[r] for r in names[:10]}, "c2")
    sync("ten_changed")
    heads = git.refs("src.git")
    _fast_import(git, "src.git", {r: heads[r] for r in names}, "c3")
    sync("all_changed")

    source = git.refs("src.git")
    assert git.refs("dst1.git") == source == git.refs("dst2.git")
    meter.results["ref_states"] = _count(p, RefState)
    meter.write()


def test_req_nfr_03_trigger_to_start_latency(platform: Platform, git_server: GitHttpServer) -> None:
    """Without a backlog, a run starts within the worker's claim interval (2 s)."""
    p, git = platform, git_server
    meter = Meter(p, "trigger-latency")
    git.create_repo("src")
    git.create_repo("dst")
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c1"))
    setup = register_git_server(p, git)
    job_id = p.api.post(
        p.t("/jobs"),
        {
            "name": "small",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "t", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
            "poll_interval_seconds": None,
        },
        expect=201,
    )["job"]["id"]
    stop = threading.Event()
    loop = threading.Thread(target=p.agent.run_forever, args=(stop,), daemon=True)
    loop.start()
    latencies, durations = [], []
    try:
        for _ in range(10):
            run_id = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
            deadline = time.monotonic() + 60
            while (run := p.api.get(p.t(f"/runs/{run_id}")))["finished_at"] is None:
                assert time.monotonic() < deadline
                time.sleep(0.05)
            assert run["status"] == "succeeded"
            created, started, finished = (
                _parse(run["created_at"]),
                _parse(run["started_at"]),
                _parse(run["finished_at"]),
            )
            latencies.append((started - created).total_seconds())
            durations.append((finished - started).total_seconds())
    finally:
        stop.set()
        loop.join(timeout=30)
    meter.results["trigger_to_start"] = _ms(latencies)
    meter.results["small_run_duration"] = _ms(durations)
    meter.write()


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def test_req_nfr_03_polling_1000_jobs(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1000 jobs polled every 5 minutes need 3.3 probes/s; measure what we sustain."""
    p, git = platform, git_server
    meter = Meter(p, "polling")
    meter.results["jobs"] = JOBS
    git.create_repo("src")
    git.create_repo("dst")
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c1"))
    setup = register_git_server(p, git)
    body = {
        "remotes": [
            remote(setup, "s", "source", "src.git"),
            remote(setup, "t", "target", "dst.git"),
        ],
        "rules": [{"source_pattern": "refs/heads/*"}],
    }
    with meter.step("create_jobs"):
        ids = [
            p.api.post(p.t("/jobs"), {**body, "name": f"j{i:04d}"}, expect=201)["job"]["id"]
            for i in range(JOBS)
        ]
    meter.results["create_jobs"]["per_job_ms"] = round(
        meter.results["create_jobs"]["wall_s"] * 1000 / JOBS, 2
    )
    # As if every job had synced once: probes then find nothing to do.
    snapshot = p.api.get(p.t(f"/jobs/{ids[0]}/revisions/1"))["snapshot"]
    current = fingerprint(make_rules(rules_from_snapshot(snapshot)), git.refs("src.git"))
    with p.app.state.sessionmaker() as db:
        db.execute(update(SyncJob).values(source_fingerprint=current))
        db.commit()

    # 1. Server side alone: lease and report every probe, no git.
    client = p.agent.client
    claims: list[float] = []
    reports: list[float] = []
    with meter.step("server_probe_cycle") as extra:
        handed = 0
        while True:
            started = time.perf_counter()
            probes = client.claim_work(0, 64).probes
            claims.append(time.perf_counter() - started)
            if not probes:
                break
            for probe in probes:
                started = time.perf_counter()
                out = client.report_probe(
                    probe.job_id,
                    ProbeReport(
                        lease_token=probe.lease_token, revision=probe.revision, fingerprint=current
                    ),
                )
                reports.append(time.perf_counter() - started)
                assert not out.triggered
            handed += len(probes)
        assert handed == JOBS
        extra["claim_64"] = _ms(claims[:-1])
        extra["report"] = _ms(reports)
    meter.results["server_probe_cycle"]["probes_per_s"] = round(
        JOBS / meter.results["server_probe_cycle"]["wall_s"], 1
    )

    # 2. What a worker does between probes: claims that find nothing due.
    idle: list[float] = []
    for _ in range(50):
        started = time.perf_counter()
        work = client.claim_work(4, 4)
        idle.append(time.perf_counter() - started)
        assert work.runs == [] and work.probes == []
    meter.results["idle_claim"] = _ms(idle)

    # 3. End to end: real ls-remote on PROBE_THREADS workers' worth of threads.
    with p.app.state.sessionmaker() as db:
        db.execute(update(SyncJob).values(next_probe_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    with p.app.state.sessionmaker() as db:
        zone = db.scalar(select(GitServer.zone_id).where(GitServer.id == setup.server_id))
    agents = []
    for i in range(PROBE_THREADS):
        token = p.api.post(
            "/api/v1/admin/workers", {"name": f"probe-{i}", "zone_ids": [zone]}, expect=201
        )["token"]
        http = TestClient(p.app)
        agents.append(
            WorkerAgent(
                WorkerClient("http://testserver", token, http=http),
                Path(p.settings.data_dir) / f"cache-{i}",
                max_probes=4,
            )
        )
    done = [0] * PROBE_THREADS

    def drain(i: int) -> None:
        while (n := agents[i].probe_once()) > 0:
            done[i] += n

    with meter.step("end_to_end_probes") as extra:
        threads = [threading.Thread(target=drain, args=(i,)) for i in range(PROBE_THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=1800)
        extra["probes"] = sum(done)
    assert sum(done) == JOBS
    meter.results["end_to_end_probes"]["probes_per_s"] = round(
        JOBS / meter.results["end_to_end_probes"]["wall_s"], 1
    )
    assert _count(p, Run) == 0  # nothing changed, so no run and no history

    # 4. A backlog: every job's reconcile falls due at once.
    with p.app.state.sessionmaker() as db:
        db.execute(update(SyncJob).values(next_reconcile_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    with meter.step("schedule_reconciles") as extra:
        queued = 0
        with p.app.state.sessionmaker() as db:
            while n := schedule_reconciles(db):
                queued += n
        extra["queued"] = queued
    assert queued == JOBS
    with p.app.state.sessionmaker() as db:  # room for every sample's run
        db.execute(update(Worker).where(Worker.builtin.is_(True)).values(max_concurrency=64))
        db.commit()
    claim_one: list[float] = []
    for _ in range(10):
        started = time.perf_counter()
        assert len(client.claim(1)) == 1
        claim_one.append(time.perf_counter() - started)
    meter.results["claim_with_backlog"] = _ms(claim_one)
    started = time.perf_counter()
    p.api.get(p.t("/runs"), params={"limit": 50})
    meter.results["runs_first_page_s"] = round(time.perf_counter() - started, 3)
    meter.write()
