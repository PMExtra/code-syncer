"""Polling probes and scheduled reconciles (REQ-TRG-02, REQ-TRG-04, design §9.5)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from code_syncer.core.errors import ErrorCode
from code_syncer.core.plan import Action, ItemStatus
from code_syncer.core.protocol import ProbeReport, RefResultReport, RunResultReport
from code_syncer.server.background import BackgroundLoop
from code_syncer.server.models import Credential, Run, RunTrigger, SyncJob, utcnow
from code_syncer.server.services import probes as probe_service
from code_syncer.server.services import runs as run_service
from code_syncer.server.services.probes import schedule_reconciles
from code_syncer.worker.client import LeaseLost
from tests.integration.conftest import TOKEN, Platform
from tests.integration.git_server import GitHttpServer
from tests.integration.test_scheduling import Zones, _together

ADMIN = "/api/v1/admin"


@pytest.fixture
def zones(platform: Platform, git_server: GitHttpServer) -> Zones:
    git_server.create_repo("src")
    git_server.create_repo("dst")
    git_server.set_ref("src.git", "refs/heads/main", git_server.commit("src.git", "c1"))
    return Zones(platform, git_server)


def _due(p: Platform, job_id: str, *, reconcile: bool = False) -> None:
    """Make the job's next probe (or reconcile) due now, as time passing would."""
    with p.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        if reconcile:
            job.next_reconcile_at = utcnow() - timedelta(seconds=1)
        else:
            job.next_probe_at = utcnow() - timedelta(seconds=1)
        db.commit()


def _runs(p: Platform, job_id: str) -> list[tuple[str, list[str]]]:
    """(status, trigger types) of the job's runs, oldest first."""
    with p.app.state.sessionmaker() as db:
        runs = db.scalars(select(Run).where(Run.job_id == job_id).order_by(Run.created_at)).all()
        return [
            (
                r.status,
                list(db.scalars(select(RunTrigger.type).where(RunTrigger.run_id == r.id))),
            )
            for r in runs
        ]


def _job(p: Platform, job_id: str) -> dict[str, Any]:
    job: dict[str, Any] = p.api.get(p.t(f"/jobs/{job_id}"))
    return job


def _put(p: Platform, job_id: str, **changes: Any) -> dict[str, Any]:
    job = _job(p, job_id)
    body = {
        "name": job["name"],
        "remotes": [
            {k: r[k] for k in ("name", "role", "git_server_id", "repo_path", "credential_id")}
            for r in job["remotes"]
        ],
        "rules": [{"source_pattern": r["source_pattern"]} for r in job["rules"]],
        "poll_interval_seconds": job["poll_interval_seconds"],
        "reconcile_interval_seconds": job["reconcile_interval_seconds"],
        **changes,
    }
    r = p.api.client.put(
        p.t(f"/jobs/{job_id}"),
        json=body,
        headers={"X-CSRF-Token": p.api.csrf, "If-Match": f'"{job["version"]}"'},
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()["job"]
    return out


def test_req_trg_02_probes_create_runs_only_when_watched_refs_change(
    platform: Platform, zones: Zones, git_server: GitHttpServer
) -> None:
    p, git = platform, git_server
    job_id = zones.job("j")
    assert _job(p, job_id)["next_probe_at"] is not None  # a new job is probed at once

    # The first probe has no fingerprint to compare with: it syncs.
    assert p.agent.probe_once() == 1
    assert _runs(p, job_id) == [("queued", ["poll"])]
    assert p.agent.run_once() == 1
    assert _runs(p, job_id) == [("succeeded", ["poll"])]
    probed = _job(p, job_id)
    assert probed["last_probe_at"] is not None and probed["probe_error"] is None

    # Not due again until an interval has passed.
    assert p.agent.probe_once() == 0

    # Due, but nothing changed: no run, no history.
    _due(p, job_id)
    assert p.agent.probe_once() == 1
    assert len(_runs(p, job_id)) == 1

    # A ref outside the rules changes: still nothing.
    git.set_ref("src.git", "refs/notes/x", git.commit("src.git", "note"))
    _due(p, job_id)
    assert p.agent.probe_once() == 1
    assert len(_runs(p, job_id)) == 1

    # A watched ref changes: one poll run.
    git.set_ref("src.git", "refs/heads/dev", git.commit("src.git", "dev"))
    _due(p, job_id)
    assert p.agent.probe_once() == 1
    assert _runs(p, job_id)[-1] == ("queued", ["poll"])


def test_req_trg_02_probes_skip_busy_disabled_and_unpolled_jobs(
    platform: Platform, zones: Zones
) -> None:
    p = platform
    busy, off, disabled = zones.job("busy"), zones.job("off"), zones.job("disabled")
    zones.sync(busy)  # a queued run will see any change anyway
    assert _put(p, off, poll_interval_seconds=None)["next_probe_at"] is None
    _put(p, disabled, enabled=False)
    assert p.agent.probe_once() == 0

    # Once the run has finished, the job is probed again. (The job whose polling was
    # turned off before it ever synced got a run from that save, design §9.5.)
    assert p.agent.run_once() == 2
    assert p.agent.probe_once() == 1


def test_req_trg_02_deleted_team_is_not_probed(platform: Platform, zones: Zones) -> None:
    p = platform
    zones.job("j")
    p.api.call("DELETE", f"{ADMIN}/teams/alpha", 204)
    assert p.agent.probe_once() == 0


def test_req_exe_04_probe_goes_to_a_worker_covering_the_source_zone(
    platform: Platform, zones: Zones
) -> None:
    job_id = zones.job("j", zone="far")
    # Leave the built-in worker out: it covers every zone.
    near = zones.worker("near-worker", "near")
    far = zones.worker("far-worker", "far")
    assert near.claim_work(0, 4).probes == []
    [probe] = far.claim_work(0, 4).probes
    assert probe.job_id == job_id and probe.source.role == "source"
    assert probe.source.credential.secret  # the worker needs it to list the refs
    assert [r.source_pattern for r in probe.rules] == ["refs/heads/*"]


def test_probe_denied_by_policy_is_recorded_and_postponed(platform: Platform, zones: Zones) -> None:
    """ADR-0019: the source needs read access; a denied probe waits an interval."""
    p = platform
    job_id = zones.job("j")
    p.api.put(
        f"{ADMIN}/git-servers/{zones.server['near']}/team-access",
        {"team": "alpha", "access": "visible"},
    )
    assert p.agent.probe_once() == 0
    job = _job(p, job_id)
    assert job["probe_error"]["code"] == "POLICY_DENIED"
    assert job["next_probe_at"] > job["last_probe_at"]
    assert _runs(p, job_id) == []
    assert p.agent.probe_once() == 0  # postponed, not retried at once


def test_probe_auth_failure_marks_the_source_credential_invalid(
    platform: Platform, zones: Zones
) -> None:
    """design §8.8: AUTH_FAILED invalidates the credential; a later success clears it."""
    p = platform
    job_id = zones.job("j")
    cred = p.t(f"/credentials/{zones.cred['near']}")
    p.api.call("PATCH", cred, 200, json={"secret": "wrong"})
    assert p.agent.probe_once() == 1
    job = _job(p, job_id)
    assert job["probe_error"]["code"] == "AUTH_FAILED"
    assert "wrong" not in job["probe_error"]["message"]
    assert p.api.get(cred)["status"] == "invalid"
    assert _runs(p, job_id) == []

    p.api.call("PATCH", cred, 200, json={"secret": TOKEN})
    _due(p, job_id)
    assert p.agent.probe_once() == 1
    assert _job(p, job_id)["probe_error"] is None
    assert _runs(p, job_id) == [("queued", ["poll"])]


def test_probe_lease_is_checked(platform: Platform, zones: Zones) -> None:
    p = platform
    job_id = zones.job("j")
    client = p.agent.client
    [probe] = client.claim_work(0, 1).probes
    ok = ProbeReport(lease_token=probe.lease_token, revision=probe.revision, fingerprint="f")
    with pytest.raises(LeaseLost):
        client.report_probe(job_id, ok.model_copy(update={"lease_token": "forged"}))
    assert client.report_probe(job_id, ok).triggered
    with pytest.raises(LeaseLost):  # one report per lease
        client.report_probe(job_id, ok)

    # A lease that has expired is refused as well.
    assert p.agent.run_once() == 1  # the poll run the report queued
    _due(p, job_id)
    [again] = client.claim_work(0, 1).probes
    with p.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        job.probe_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    with pytest.raises(LeaseLost):
        client.report_probe(
            job_id, ProbeReport(lease_token=again.lease_token, revision=again.revision)
        )


def test_failed_probe_without_a_code_is_recorded(platform: Platform, zones: Zones) -> None:
    p = platform
    job_id = zones.job("j")
    client = p.agent.client
    [probe] = client.claim_work(0, 1).probes
    report = ProbeReport(lease_token=probe.lease_token, revision=probe.revision)
    assert not client.report_probe(job_id, report).triggered
    assert _job(p, job_id)["probe_error"]["code"] == ErrorCode.INTERNAL_ERROR


def test_concurrent_claims_never_hand_out_the_same_probe(platform: Platform, zones: Zones) -> None:
    jobs = {zones.job(f"j{i}") for i in range(6)}
    workers = [zones.worker(f"w{i}", "near") for i in range(4)]
    results = _together(4, lambda i: workers[i].claim_work(0, 6).probes)
    handed = [probe.job_id for batch in results for probe in batch]
    assert sorted(handed) == sorted(jobs)


def test_workers_that_do_not_ask_for_probes_get_none(platform: Platform, zones: Zones) -> None:
    """Protocol v1 stays compatible: an older worker's claim has no max_probes."""
    p = platform
    zones.job("j")
    worker = zones.worker("old", "near")
    assert worker.claim_work(1, 0).probes == []
    with p.app.state.sessionmaker() as db:
        assert db.scalars(select(SyncJob.probe_token_hash)).all() == [None]


def test_saving_restarts_the_poll_schedule_only_when_it_changes(
    platform: Platform, zones: Zones
) -> None:
    p = platform
    job_id = zones.job("j")
    assert p.agent.probe_once() == 1
    assert p.agent.run_once() == 1  # the first probe's poll run
    later = _job(p, job_id)["next_probe_at"]
    assert _put(p, job_id, name="renamed")["next_probe_at"] == later
    restarted = _put(p, job_id, poll_interval_seconds=600)["next_probe_at"]
    assert restarted < later
    assert p.agent.probe_once() == 1


def test_req_trg_04_reconcile_runs_on_schedule(platform: Platform, zones: Zones) -> None:
    p = platform
    job_id = zones.job("j")
    created = _job(p, job_id)
    assert created["next_reconcile_at"] is not None
    with p.app.state.sessionmaker() as db:
        assert schedule_reconciles(db) == 0  # not due for a day

    _due(p, job_id, reconcile=True)
    BackgroundLoop(p.app.state.sessionmaker, p.settings).tick()
    with p.app.state.sessionmaker() as db:
        assert schedule_reconciles(db) == 0  # pushed one interval on
    assert _runs(p, job_id) == [("queued", ["reconcile"])]
    assert _job(p, job_id)["next_reconcile_at"] > created["next_reconcile_at"]

    # Due again while the run waits: the trigger merges into it.
    _due(p, job_id, reconcile=True)
    with p.app.state.sessionmaker() as db:
        assert schedule_reconciles(db) == 1
    assert _runs(p, job_id) == [("queued", ["reconcile", "reconcile"])]


def test_req_trg_04_reconcile_schedule_follows_the_settings(
    platform: Platform, zones: Zones
) -> None:
    p = platform
    job_id = zones.job("j")
    first = _job(p, job_id)["next_reconcile_at"]
    assert _put(p, job_id, reconcile_interval_seconds=None)["next_reconcile_at"] is None
    _put(p, job_id, reconcile_interval_seconds=3600)
    restarted = _job(p, job_id)["next_reconcile_at"]
    assert restarted < first  # one hour from now instead of a day
    _put(p, job_id, enabled=False)
    _due(p, job_id, reconcile=True)
    with p.app.state.sessionmaker() as db:
        assert schedule_reconciles(db) == 0  # a disabled job does not run


def test_claimed_runs_reach_the_worker_when_probes_cannot_be_leased(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runs are committed as claimed before probes are leased: losing them would
    leave them running until their leases expire."""
    p = platform
    run_id = zones.sync(zones.job("j"))

    def broken(*_: Any) -> Any:
        raise RuntimeError("probe leasing broke")

    monkeypatch.setattr(probe_service, "claim_probes", broken)
    work = p.agent.client.claim_work(1, 4)
    assert [r.run_id for r in work.runs] == [run_id] and work.probes == []
    with pytest.raises(RuntimeError):  # with no runs at stake, the error is the answer
        p.agent.client.claim_work(1, 4)


def test_probe_reported_after_polling_was_turned_off_queues_nothing(
    platform: Platform, zones: Zones
) -> None:
    p = platform
    job_id = zones.job("j")
    [probe] = p.agent.client.claim_work(0, 1).probes
    _put(p, job_id, poll_interval_seconds=None)
    report = ProbeReport(
        lease_token=probe.lease_token, revision=probe.revision, error_code=ErrorCode.NETWORK_ERROR
    )
    assert not p.agent.client.report_probe(job_id, report).triggered
    assert _job(p, job_id)["probe_error"] is None  # no stale error on a job not polled
    # Never synced and no longer polled: the save queued its run (design §9.5).
    assert _runs(p, job_id) == [("queued", ["config"])]
    assert p.agent.run_once() == 1
    _put(p, job_id, poll_interval_seconds=300)
    [probe] = p.agent.client.claim_work(0, 1).probes
    _put(p, job_id, poll_interval_seconds=None)
    report = ProbeReport(lease_token=probe.lease_token, revision=probe.revision, fingerprint="f")
    assert not p.agent.client.report_probe(job_id, report).triggered
    assert len(_runs(p, job_id)) == 1


def test_req_trg_02_a_scoped_run_leaves_the_other_changes_to_polling(
    platform: Platform, zones: Zones, git_server: GitHttpServer
) -> None:
    """A run that synced only some refs must not make the probe think the rest was
    handled (design §9.5)."""
    p, git = platform, git_server
    job_id = zones.job("j")
    zones.sync(job_id)
    assert p.agent.run_once() == 1
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c2"))
    git.set_ref("src.git", "refs/heads/dev", git.commit("src.git", "dev"))
    zones.sync(job_id, refs=["refs/heads/dev"])
    assert p.agent.run_once() == 1
    assert p.agent.probe_once() == 1
    assert _runs(p, job_id)[-1] == ("queued", ["poll"])  # main is still to sync


def test_unprobeable_job_is_moved_on(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job that cannot be probed must not sit at the head of every claim's page."""
    p = platform
    job_id = zones.job("j")
    monkeypatch.setattr(run_service.ClaimContext, "resolve", lambda self, job_id: None)
    assert p.agent.probe_once() == 0
    job = _job(p, job_id)
    assert job["probe_error"]["code"] == "INTERNAL_ERROR"
    assert job["next_probe_at"] > job["last_probe_at"]


def test_one_broken_reconcile_does_not_block_the_others(
    platform: Platform, zones: Zones, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = platform
    broken, fine = zones.job("broken"), zones.job("fine")
    _due(p, broken, reconcile=True)
    _due(p, fine, reconcile=True)
    trigger = run_service.trigger

    def fails_for_one(db: Any, job: SyncJob, *args: Any, **kw: Any) -> Any:
        if job.id == broken:
            raise RuntimeError("could not queue run")
        return trigger(db, job, *args, **kw)

    monkeypatch.setattr(run_service, "trigger", fails_for_one)
    with p.app.state.sessionmaker() as db:
        assert schedule_reconciles(db) == 1
    assert _runs(p, fine) == [("queued", ["reconcile"])] and _runs(p, broken) == []


def test_auth_failure_with_a_replaced_secret_leaves_the_credential_alone(
    platform: Platform, zones: Zones
) -> None:
    """design §8.8: a run or probe handed the old secret must not invalidate the new one."""
    p = platform
    job_id = zones.job("j")
    cred = p.t(f"/credentials/{zones.cred['near']}")
    client = p.agent.client

    # A probe leased with the old secret reports after the secret was replaced.
    [probe] = client.claim_work(0, 1).probes
    p.api.call("PATCH", cred, 200, json={"secret": "replaced"})
    failed = ProbeReport(
        lease_token=probe.lease_token, revision=probe.revision, error_code=ErrorCode.AUTH_FAILED
    )
    client.report_probe(job_id, failed)
    assert p.api.get(cred)["status"] == "unknown"
    assert _job(p, job_id)["probe_error"]["code"] == "AUTH_FAILED"  # still worth showing

    # The same for a run.
    zones.sync(job_id)
    [spec] = client.claim(1)
    p.api.call("PATCH", cred, 200, json={"secret": TOKEN})
    source = next(r for r in spec.remotes if r.role == "source")
    report = RunResultReport(
        lease_token=spec.lease_token, error_code=ErrorCode.AUTH_FAILED, error_remote_id=source.id
    )
    client.report(spec.run_id, report)
    assert p.api.get(cred)["status"] == "unknown"

    # With the secret it was handed, the failure does count.
    zones.sync(job_id)
    [spec] = client.claim(1)
    client.report(spec.run_id, report.model_copy(update={"lease_token": spec.lease_token}))
    assert p.api.get(cred)["status"] == "invalid"


def test_credential_versions_count_every_change(platform: Platform, zones: Zones) -> None:
    """design §8.8: the secret and the username both change what a run authenticates
    with; a corrected username also clears an invalid status."""
    p = platform
    cred_id = zones.cred["near"]
    cred = p.t(f"/credentials/{cred_id}")

    def version() -> int:
        with p.app.state.sessionmaker() as db:
            found = db.get(Credential, cred_id)
            assert found is not None
            return int(found.secret_version)

    assert version() == 1
    p.api.call("PATCH", cred, 200, json={"secret": "s2"})
    p.api.call("PATCH", cred, 200, json={"name": "renamed"})  # not an authentication change
    assert version() == 2
    with p.app.state.sessionmaker() as db:
        found = db.get(Credential, cred_id)
        assert found is not None
        found.status = "invalid"
        db.commit()
    assert p.api.call("PATCH", cred, 200, json={"username": "other"})["status"] == "unknown"
    assert version() == 3
    p.api.call("PATCH", cred, 200, json={"username": "other2", "secret": "s3"})
    assert version() == 4  # one save, one new version


def _fingerprint(p: Platform, job_id: str) -> str | None:
    with p.app.state.sessionmaker() as db:
        job = db.get(SyncJob, job_id)
        assert job is not None
        fingerprint: str | None = job.source_fingerprint
        return fingerprint


def test_req_trg_02_a_new_revision_is_synced_by_the_next_probe(
    platform: Platform, zones: Zones, git_server: GitHttpServer
) -> None:
    """design §9.5: a changed configuration has not been applied to what the source
    already holds, even though the source itself did not change."""
    p = platform
    job_id = zones.job("j")
    assert p.agent.probe_once() == 1
    assert p.agent.run_once() == 1
    assert _fingerprint(p, job_id) is not None
    _put(p, job_id, name="renamed", timeout_seconds=600)  # syncs the same: nothing to do
    assert _fingerprint(p, job_id) is not None
    rules = [{"source_pattern": "refs/heads/*", "target_pattern": "refs/heads/copy/*"}]
    _put(p, job_id, rules=rules)
    assert _fingerprint(p, job_id) is None
    assert p.agent.probe_once() == 1  # due at once
    assert _runs(p, job_id)[-1] == ("queued", ["poll"])
    assert p.agent.run_once() == 1
    assert "refs/heads/copy/main" in git_server.refs("dst.git")


def test_req_trg_02_mendable_failures_stay_visible_to_polling(
    platform: Platform, zones: Zones
) -> None:
    """design §9.5: a full run whose pushes failed for a passing reason must not make
    the probe think the source was dealt with once the retries are used up."""
    p = platform
    job_id = zones.job("j")
    zones.sync(job_id)
    [spec] = p.agent.client.claim(1)
    target = next(r for r in spec.remotes if r.role == "target")
    failed = RefResultReport(
        target_remote_id=target.id,
        rule_key=spec.rules[0].key,
        source_ref="refs/heads/main",
        source_sha="a" * 40,
        target_ref="refs/heads/main",
        old_sha=None,
        new_sha="a" * 40,
        action=Action.CREATE,
        status=ItemStatus.FAILED,
        reason_code=ErrorCode.NETWORK_ERROR,
    )
    report = RunResultReport(
        lease_token=spec.lease_token, source_fingerprint="f" * 64, ref_results=[failed]
    )
    p.agent.client.report(spec.run_id, report)
    assert _fingerprint(p, job_id) is None


def test_req_trg_02_a_run_of_an_earlier_revision_leaves_the_fingerprint_alone(
    platform: Platform, zones: Zones
) -> None:
    """design §9.5: saved while it ran, the job's new configuration is still to apply."""
    p = platform
    job_id = zones.job("j")
    zones.sync(job_id)
    [spec] = p.agent.client.claim(1)
    rules = [{"source_pattern": "refs/heads/*", "target_pattern": "refs/heads/copy/*"}]
    _put(p, job_id, rules=rules)
    p.agent.client.report(
        spec.run_id, RunResultReport(lease_token=spec.lease_token, source_fingerprint="f" * 64)
    )
    assert _fingerprint(p, job_id) is None


def test_req_trg_02_transient_failures_count_whatever_the_retry_setting(
    platform: Platform, zones: Zones
) -> None:
    """design §9.5: with automatic retries switched off, a failed push is still not
    taken for a source that was dealt with."""
    p = platform
    p.settings.retry_max_attempts = 0
    job_id = zones.job("j")
    zones.sync(job_id)
    [spec] = p.agent.client.claim(1)
    report = RunResultReport(
        lease_token=spec.lease_token,
        source_fingerprint="f" * 64,
        error_code=ErrorCode.NETWORK_ERROR,
    )
    p.agent.client.report(spec.run_id, report)
    assert _runs(p, job_id) == [("failed", ["manual"])]  # no retry queued
    assert _fingerprint(p, job_id) is None


def test_req_trg_02_an_unpolled_job_runs_when_what_it_syncs_changes(
    platform: Platform, zones: Zones, git_server: GitHttpServer
) -> None:
    """design §9.5: without probes, the save itself queues the run that applies a
    configuration not synced yet; a save that syncs the same queues nothing."""
    p = platform
    job_id = zones.job("j")
    _put(p, job_id, poll_interval_seconds=None)
    assert _runs(p, job_id) == [("queued", ["config"])]  # no probe will sync it first
    assert p.agent.run_once() == 1
    _put(p, job_id, poll_interval_seconds=None, name="unpolled")
    assert len(_runs(p, job_id)) == 1
    rules = [{"source_pattern": "refs/heads/*", "target_pattern": "refs/heads/copy/*"}]
    _put(p, job_id, rules=rules, poll_interval_seconds=None)
    assert _runs(p, job_id)[1:] == [("queued", ["config"])]
    assert p.agent.run_once() == 1
    assert "refs/heads/copy/main" in git_server.refs("dst.git")

    # Changed while disabled: nothing runs until it is enabled again.
    tags = [{"source_pattern": "refs/tags/*"}]
    _put(p, job_id, rules=rules, poll_interval_seconds=None, enabled=False)
    _put(p, job_id, rules=tags, poll_interval_seconds=None, enabled=False)
    assert len(_runs(p, job_id)) == 2
    _put(p, job_id, rules=tags, poll_interval_seconds=None)
    assert _runs(p, job_id)[2:] == [("queued", ["config"])]
    assert p.agent.run_once() == 1
    # Disabled and enabled with nothing left to apply.
    _put(p, job_id, rules=tags, poll_interval_seconds=None, enabled=False)
    _put(p, job_id, rules=tags, poll_interval_seconds=None)
    assert len(_runs(p, job_id)) == 3


def test_req_trg_05_a_config_run_skips_a_retrys_backoff(platform: Platform, zones: Zones) -> None:
    """design §9.2: whoever saved the job is waiting, as with a manual trigger."""
    p = platform
    job_id = zones.job("j")
    _put(p, job_id, poll_interval_seconds=None)
    with p.app.state.sessionmaker() as db:
        run = db.scalars(select(Run).where(Run.job_id == job_id)).one()
        run.not_before = utcnow() + timedelta(hours=1)
        db.commit()
    assert p.agent.run_once() == 0
    _put(p, job_id, rules=[{"source_pattern": "refs/tags/*"}], poll_interval_seconds=None)
    assert _runs(p, job_id) == [("queued", ["config", "config"])]
    assert p.agent.run_once() == 1


def test_req_trg_02_a_mended_credential_is_synced_again(platform: Platform, zones: Zones) -> None:
    """design §9.5: what failed to authenticate was recorded as dealt with; a new
    secret, or a check finding the credential valid again, makes polling sync it."""
    p = platform
    job_id = zones.job("j")
    cred_id = zones.cred["near"]
    cred = p.t(f"/credentials/{cred_id}")

    def seen(status: str | None = None) -> None:
        with p.app.state.sessionmaker() as db:
            job = db.get(SyncJob, job_id)
            found = db.get(Credential, cred_id)
            assert job is not None and found is not None
            job.source_fingerprint = "f" * 64
            if status:
                found.status = status
            db.commit()

    seen()
    p.api.call("PATCH", cred, 200, json={"name": "renamed"})
    assert _fingerprint(p, job_id) == "f" * 64
    p.api.call("PATCH", cred, 200, json={"secret": TOKEN})
    assert _fingerprint(p, job_id) is None

    source = next(r for r in _job(p, job_id)["remotes"] if r["credential_id"] == cred_id)
    check = {"credential_id": cred_id, "repo_path": source["repo_path"]}
    p.agent.client.heartbeat(0)
    seen("valid")
    p.api.post(p.t("/credential-inspections"), check, expect=202)
    assert p.agent.credential_task_once() == 1
    assert _fingerprint(p, job_id) == "f" * 64  # it was never in doubt
    seen("invalid")
    p.api.post(p.t("/credential-inspections"), check, expect=202)
    assert p.agent.credential_task_once() == 1
    assert p.api.get(cred)["status"] == "valid"
    assert _fingerprint(p, job_id) is None
