"""Data retention clean-up (REQ-AUD-07, REQ-AUD-05, design §14.3)."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from code_syncer.config import RetentionSection
from code_syncer.core.outcome import RunStatus
from code_syncer.core.plan import Action, ItemStatus
from code_syncer.server.background import BackgroundLoop
from code_syncer.server.config import Settings
from code_syncer.server.models import (
    AuditLog,
    JobConfigRevision,
    RefResult,
    Run,
    RunTrigger,
    SyncJob,
    utcnow,
)
from code_syncer.server.run_logs import RunLogStore
from code_syncer.server.services import runs as runs_service
from code_syncer.server.services.retention import run_cleanup
from tests.integration.conftest import Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer

DAY = timedelta(days=1)


def _job(p: Platform, git: GitHttpServer) -> tuple[str, str]:
    git.create_repo("src")
    git.create_repo("dst")
    c1 = git.commit("src.git", "c1")
    git.set_refs("src.git", {"refs/heads/main": c1, "refs/heads/a": c1})
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "d", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]
    return str(job["id"]), c1


def _sync(p: Platform, job_id: str) -> str:
    run_id: str = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "succeeded"
    return run_id


def _db(p: Platform) -> Session:
    return p.app.state.sessionmaker()  # type: ignore[no-any-return]


def _history(p: Platform, git: GitHttpServer) -> tuple[str, str, str, str, str]:
    """A job with: a run that changed refs, an all-unchanged run, a canceled run, and a
    latest run that changed one ref and that the current ref states point to."""
    job_id, c1 = _job(p, git)
    changed = _sync(p, job_id)
    unchanged = _sync(p, job_id)
    canceled = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    p.api.post(p.t(f"/runs/{canceled}/cancel"), expect=202)
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c2", c1))
    latest = _sync(p, job_id)
    return job_id, changed, unchanged, canceled, latest


def _count(db: Session, model: type, *where: object) -> int:
    return int(db.scalar(select(func.count()).select_from(model).where(*where)) or 0)  # type: ignore[arg-type]


def _results(db: Session, run_id: str) -> list[tuple[str, str]]:
    rows = db.execute(
        select(RefResult.target_ref, RefResult.action).where(RefResult.run_id == run_id)
    )
    return sorted((r.target_ref, r.action) for r in rows)


def test_nothing_is_deleted_within_retention_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    _history(p, git_server)
    with _db(p) as db:
        before = (_count(db, Run), _count(db, RefResult), _count(db, AuditLog))
        report = run_cleanup(db, p.settings, now=utcnow() + 6 * DAY)
        assert report.done and report.deleted == {}
        assert (_count(db, Run), _count(db, RefResult), _count(db, AuditLog)) == before


def test_history_is_cleaned_by_outcome_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    job_id, changed, unchanged, canceled, latest = _history(p, git_server)
    logs = p.app.state.run_logs
    with _db(p) as db:
        log_paths = {r.id: str(r.log_path) for r in db.scalars(select(Run))}
    assert all((p.settings.log_dir / log_paths[r]).exists() for r in (changed, unchanged, latest))

    # A week later: unchanged results and runs with nothing left go.
    with _db(p) as db:
        report = run_cleanup(db, p.settings, now=utcnow() + 8 * DAY)
        assert report.done
        runs = set(db.scalars(select(Run.id)))
        assert runs == {changed, latest}  # unchanged and canceled runs are gone
        assert _count(db, RunTrigger, RunTrigger.run_id.in_([unchanged, canceled])) == 0
        assert _results(db, changed) == [("refs/heads/a", "create"), ("refs/heads/main", "create")]
        assert _results(db, latest) == [("refs/heads/main", "update")]  # noop for a went
    assert not (p.settings.log_dir / log_paths[unchanged]).exists()
    assert logs.read(log_paths[changed])  # logs of runs with changes stay

    # The run the current ref states point to stays even with no results left.
    with _db(p) as db:
        db.execute(delete(RefResult).where(RefResult.run_id == latest))
        db.commit()
        run_cleanup(db, p.settings, now=utcnow() + 30 * DAY)
        assert latest in set(db.scalars(select(Run.id)))
    p.api.get(p.t(f"/jobs/{job_id}/refs"))

    # After a year the logs of runs with changes go; the runs and their results stay.
    with _db(p) as db:
        report = run_cleanup(db, p.settings, now=utcnow() + 366 * DAY)
        assert report.done
        run = db.get(Run, changed)
        assert run is not None and run.log_path is None
        assert _results(db, changed) != []
        assert _count(db, AuditLog) == 0
    assert not (p.settings.log_dir / log_paths[changed]).exists()
    assert p.api.get(p.t(f"/runs/{changed}/log")) == ""


def test_changed_results_go_when_a_period_is_set_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    _, changed, *_ = _history(p, git_server)
    settings = replace(p.settings, retention=RetentionSection(changed_days=30))
    with _db(p) as db:
        run_cleanup(db, settings, now=utcnow() + 20 * DAY)
        assert db.get(Run, changed) is not None
        run_cleanup(db, settings, now=utcnow() + 31 * DAY)
        assert db.get(Run, changed) is None
        assert _count(db, RefResult, RefResult.run_id == changed) == 0


def test_config_revisions_follow_runs_and_audit_req_aud_05(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    job_id, changed, *_ = _history(p, git_server)
    with _db(p) as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        used = db.get(JobConfigRevision, job.current_revision_id)
        assert used is not None
        # Two later revisions that no run used; the last one becomes current.
        for number in (used.number + 1, used.number + 2):
            rev = JobConfigRevision(
                job_id=job_id, number=number, content_hash=f"h{number}", snapshot={}
            )
            db.add(rev)
            db.flush()
            job.current_revision_id = rev.id
        db.commit()
        current = job.current_revision_id

        def numbers() -> list[int]:
            return sorted(db.scalars(select(JobConfigRevision.number)))

        # Within the audit period every revision stays viewable.
        run_cleanup(db, p.settings, now=utcnow() + 30 * DAY)
        assert numbers() == [used.number, used.number + 1, used.number + 2]
        # Later the unused, superseded one goes; the one a kept run used stays.
        run_cleanup(db, p.settings, now=utcnow() + 366 * DAY)
        assert numbers() == [used.number, used.number + 2]
        assert db.get(Run, changed) is not None
        assert db.get(SyncJob, job_id).current_revision_id == current  # type: ignore[union-attr]


def test_cleanup_stops_at_its_deadline_and_resumes_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    _history(p, git_server)
    later = utcnow() + 8 * DAY
    with _db(p) as db:
        runs = _count(db, Run)
        report = run_cleanup(db, p.settings, now=later, deadline=time.monotonic())
        assert not report.done and report.deleted == {}
        assert _count(db, Run) == runs
        assert run_cleanup(db, p.settings, now=later).done
        assert _count(db, Run) == runs - 2


def test_background_loop_runs_cleanup_when_due_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    _history(p, git_server)
    settings = replace(
        p.settings,
        retention=RetentionSection(unchanged_days=1),
        cleanup_delay_seconds=3600,
        cleanup_interval_seconds=3600,
    )
    with _db(p) as db:
        for run in db.scalars(select(Run).where(Run.finished_at.is_not(None))):
            run.finished_at = _days_ago(2)
        for result in db.scalars(select(RefResult)):
            result.scanned_at = _days_ago(2)
        db.commit()
        runs = _count(db, Run)
    loop = BackgroundLoop(p.app.state.sessionmaker, settings)
    loop.cleanup_if_due()  # not yet: the first clean-up waits a while after start
    with _db(p) as db:
        assert _count(db, Run) == runs
    loop._next_cleanup = time.monotonic()
    loop.cleanup_if_due()
    with _db(p) as db:
        assert _count(db, Run) == runs - 2
    assert loop._next_cleanup > time.monotonic() + 3000  # next one a day later


def _days_ago(days: int) -> datetime:
    return utcnow() - days * DAY


def test_long_log_is_capped_through_the_worker_req_aud_07(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = platform
    cap = 200
    monkeypatch.setattr(Settings, "log_max_bytes", property(lambda _: cap))
    p.app.state.run_logs = RunLogStore(p.settings.log_dir, cap)
    job_id, _ = _job(p, git_server)
    run_id = _sync(p, job_id)
    run = p.api.get(p.t(f"/runs/{run_id}"))
    with _db(p) as db:
        stored = db.get(Run, run_id)
        assert stored is not None and stored.log_size > 2 * cap  # enough to be cut
        assert stored.log_truncated
        tail = p.settings.log_dir / (str(stored.log_path) + ".tail")
    assert not tail.exists()  # merged once the run's end was committed
    text = p.api.get(p.t(f"/runs/{run_id}/log"))
    assert "bytes truncated ...]" in text
    assert len(text.encode()) < 2 * cap
    assert run["status"] == "succeeded"


def test_unreadable_log_does_not_block_the_run_req_aud_07(
    platform: Platform, git_server: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = platform

    def broken(*_: object) -> None:
        raise EOFError("Compressed file ended before the end-of-stream marker was reached")

    monkeypatch.setattr(RunLogStore, "truncated", broken)
    monkeypatch.setattr(RunLogStore, "finish", broken)
    job_id, _ = _job(p, git_server)
    _sync(p, job_id)  # the run still ends as succeeded


def test_queued_runs_and_their_job_are_left_alone_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    job_id, _ = _job(p, git_server)
    queued = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    with _db(p) as db:
        revisions = _count(db, JobConfigRevision)
        run_cleanup(db, p.settings, now=utcnow() + 1000 * DAY)
        assert db.get(Run, queued) is not None
        assert _count(db, JobConfigRevision) == revisions  # the current one stays
    p.agent.run_once()  # and the run can still be carried out
    assert p.api.get(p.t(f"/runs/{queued}"))["status"] == "succeeded"


def test_failed_runs_are_kept_longer_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    _, _, unchanged, canceled, _ = _history(p, git_server)
    with _db(p) as db:
        db.execute(update(Run).where(Run.id == canceled).values(status=RunStatus.FAILED))
        db.commit()
        run_cleanup(db, p.settings, now=utcnow() + 8 * DAY)
        assert db.get(Run, unchanged) is None
        assert db.get(Run, canceled) is not None
        run_cleanup(db, p.settings, now=utcnow() + 91 * DAY)
        assert db.get(Run, canceled) is None


def test_failed_unchanged_results_are_kept_as_failures_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """A target that cannot be listed fails as a ``noop`` result: it is a failure to
    keep 90 days, not an unchanged ref to drop after a week."""
    p = platform
    _, _, unchanged, _, _ = _history(p, git_server)
    with _db(p) as db:
        db.execute(
            update(RefResult)
            .where(RefResult.run_id == unchanged, RefResult.target_ref == "refs/heads/a")
            .values(status=ItemStatus.FAILED, reason_code="NETWORK_ERROR")
        )
        db.execute(update(Run).where(Run.id == unchanged).values(status=RunStatus.PARTIAL))
        db.commit()

        run_cleanup(db, p.settings, now=utcnow() + 89 * DAY)
        assert _results(db, unchanged) == [("refs/heads/a", "noop")]
        assert db.get(Run, unchanged) is not None

        run_cleanup(db, p.settings, now=utcnow() + 91 * DAY)
        assert _results(db, unchanged) == []
        assert db.get(Run, unchanged) is None


def test_logs_are_finished_only_when_the_transaction_commits_req_aud_07(
    platform: Platform,
) -> None:
    """trigger() uses a savepoint inside complete(); neither its release nor its
    rollback may finish or forget the logs of the outer transaction."""
    finished: list[str] = []

    class Store:
        def finish(self, relative: str, received: int) -> None:
            finished.append(relative)

    with _db(platform) as db:
        db.info[runs_service._LOGS_TO_FINISH] = [(Store(), "a.log.gz", 1)]
        db.begin_nested().commit()
        nested = db.begin_nested()
        nested.rollback()
        assert finished == []
        db.commit()
        assert finished == ["a.log.gz"]
        db.execute(select(func.count()).select_from(Run))  # complete() works in a transaction
        db.info[runs_service._LOGS_TO_FINISH] = [(Store(), "b.log.gz", 1)]
        db.rollback()
        db.commit()
        assert finished == ["a.log.gz"]  # a rolled-back end is forgotten


def test_ref_results_are_kept_by_their_own_outcome_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """Failed and skipped results stay 90 days next to changed ones, which stay for
    good; a run stays while any of its results does."""
    p = platform
    _, changed, unchanged, _, _ = _history(p, git_server)
    with _db(p) as db:
        db.execute(
            update(RefResult)
            .where(RefResult.run_id == changed, RefResult.target_ref == "refs/heads/a")
            .values(status=ItemStatus.FAILED, reason_code="PUSH_REJECTED")
        )
        db.execute(
            update(RefResult)
            .where(RefResult.run_id == unchanged, RefResult.target_ref == "refs/heads/a")
            .values(status=ItemStatus.SKIPPED, action=Action.CREATE)
        )
        db.commit()

        def statuses(run_id: str) -> list[tuple[str, str, str]]:
            rows = db.execute(
                select(RefResult.target_ref, RefResult.action, RefResult.status).where(
                    RefResult.run_id == run_id
                )
            )
            return sorted((r.target_ref, r.action, r.status) for r in rows)

        # Just inside 90 days: the failed and skipped results and their runs stay;
        # only the unchanged result of the otherwise unchanged run is gone.
        run_cleanup(db, p.settings, now=utcnow() + 89 * DAY)
        assert statuses(changed) == [
            ("refs/heads/a", "create", "failed"),
            ("refs/heads/main", "create", "success"),
        ]
        assert statuses(unchanged) == [("refs/heads/a", "create", "skipped")]

        # Past 90 days they go; the changed result and its run stay.
        run_cleanup(db, p.settings, now=utcnow() + 91 * DAY)
        assert statuses(changed) == [("refs/heads/main", "create", "success")]
        assert db.get(Run, changed) is not None
        assert db.get(Run, unchanged) is None


def test_dry_run_results_are_kept_a_week_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    job_id, _ = _job(p, git_server)
    with _db(p) as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        dry = Run(job_id=job.id, team_id=job.team_id, dry_run=True)
        db.add(dry)
        db.commit()
        dry_id = dry.id
    assert p.agent.run_once() == 1
    with _db(p) as db:
        assert _count(db, RefResult, RefResult.run_id == dry_id) == 2
        assert _count(db, RefResult, RefResult.status != ItemStatus.PLANNED) == 0
        run_cleanup(db, p.settings, now=utcnow() + 6 * DAY)
        assert _count(db, RefResult, RefResult.run_id == dry_id) == 2
        assert db.get(Run, dry_id) is not None
        run_cleanup(db, p.settings, now=utcnow() + 8 * DAY)
        assert _count(db, RefResult, RefResult.run_id == dry_id) == 0
        assert db.get(Run, dry_id) is None


def test_logs_and_audit_stay_just_inside_a_year_req_aud_07(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    _, changed, *_ = _history(p, git_server)
    with _db(p) as db:
        audit = _count(db, AuditLog)
        assert audit > 0
        log_path = db.get(Run, changed).log_path  # type: ignore[union-attr]
        assert log_path is not None
        run_cleanup(db, p.settings, now=utcnow() + 364 * DAY)
        assert _count(db, AuditLog) == audit
        assert db.get(Run, changed).log_path == log_path  # type: ignore[union-attr]
    assert (p.settings.log_dir / log_path).exists()
    with _db(p) as db:
        run_cleanup(db, p.settings, now=utcnow() + 366 * DAY)
        assert _count(db, AuditLog) == 0
        assert db.get(Run, changed).log_path is None  # type: ignore[union-attr]
