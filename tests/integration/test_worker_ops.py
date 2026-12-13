"""Worker operations: platform channels and events, queue reasons, affinity, protocol.

REQ-EXE-04, REQ-NTF-01, REQ-NFR-06, design §9.3, §10.5, §13.3.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update

from code_syncer.core.protocol import (
    PROTOCOL_HEADER,
    SUPPORTED_PROTOCOL_VERSIONS,
    RunResultReport,
)
from code_syncer.server.models import NotifyState, Run, Worker, utcnow
from code_syncer.server.services import notify_delivery as delivery
from code_syncer.server.services import worker_ops
from code_syncer.worker.client import WorkerClient
from tests.integration.conftest import Platform, SyncSetup, register_git_server, remote
from tests.integration.git_server import GitHttpServer
from tests.integration.receiver import Receiver, running_receiver

PLATFORM_EVENTS = [
    "worker_offline",
    "worker_recovered",
    "worker_incompatible",
    "no_available_worker",
]


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    yield from running_receiver()


@pytest.fixture
def p(platform: Platform) -> Platform:
    platform.settings.notifications = platform.settings.notifications.model_copy(
        update={"batch_seconds": 0}
    )
    return platform


def _channel(p: Platform, receiver: Receiver, events: list[str] = PLATFORM_EVENTS) -> Any:
    body = {
        "name": "ops",
        "kind": "webhook",
        "url": receiver.url,
        "subscriptions": [{"job_id": None, "events": events}],
    }
    return p.api.post("/api/v1/admin/notify-channels", body, expect=201)


def _sent(p: Platform, receiver: Receiver) -> list[dict[str, Any]]:
    delivery.deliver_due(p.app.state.sessionmaker, p.app.state.vault, p.settings)
    sent = [n for r in receiver.requests for n in json.loads(r.body)["notifications"]]
    receiver.requests.clear()
    return sent


def _check(p: Platform, now: datetime | None = None) -> int:
    with p.app.state.sessionmaker() as db:
        return worker_ops.check(db, p.settings, now)


def _worker(p: Platform, name: str, zone_ids: list[str] | None = None) -> tuple[Any, WorkerClient]:
    body: dict[str, Any] = {"name": name, "zone_ids": zone_ids or []}
    created = p.api.post("/api/v1/admin/workers", body, expect=201)
    worker = {**created["worker"], "token": created["token"]}
    return worker, WorkerClient("http://testserver", worker["token"], http=p.new_api().client)


def _beat(client: WorkerClient) -> None:
    client.heartbeat(0)


def _job(p: Platform, git: GitHttpServer, name: str = "j") -> tuple[Any, SyncSetup]:
    for repo in ("src", "t1"):
        git.create_repo(repo)
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c1"))
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": name,
            "remotes": [
                remote(setup, "source", "source", "src.git"),
                remote(setup, "t1", "target", "t1.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]
    return job, setup


def _zone(p: Platform) -> str:
    return str(p.api.get("/api/v1/admin/zones")["items"][0]["id"])


def _set_seen(p: Platform, worker_id: str, seen: datetime | None) -> None:
    with p.app.state.sessionmaker() as db:
        db.execute(update(Worker).where(Worker.id == worker_id).values(last_seen_at=seen))
        db.commit()


def _builtin_offline(p: Platform) -> None:
    with p.app.state.sessionmaker() as db:
        db.execute(update(Worker).where(Worker.builtin.is_(True)).values(last_seen_at=None))
        db.commit()


def _run(p: Platform, run_id: str) -> Any:
    return p.api.get(p.t(f"/runs/{run_id}"))


def _states(p: Platform, event: str) -> int:
    with p.app.state.sessionmaker() as db:
        return int(db.scalar(select(func.count()).where(NotifyState.event == event)) or 0)


def test_platform_channels_take_platform_events_only_req_ntf_01(
    p: Platform, receiver: Receiver
) -> None:
    channel = _channel(p, receiver)
    assert sorted(channel["subscriptions"][0]["events"]) == sorted(PLATFORM_EVENTS)
    url = "/api/v1/admin/notify-channels"
    base = {"name": "x", "kind": "webhook", "url": receiver.url}
    team_event = {**base, "subscriptions": [{"job_id": None, "events": ["run_failed"]}]}
    p.api.post(url, team_event, expect=422)
    with_job = {**base, "subscriptions": [{"job_id": "j", "events": ["worker_offline"]}]}
    p.api.post(url, with_job, expect=422)
    # A team channel cannot take platform events, nor see platform channels.
    p.api.post(
        p.t("/notify-channels"),
        {**base, "subscriptions": [{"job_id": None, "events": ["worker_offline"]}]},
        expect=422,
    )
    assert p.api.get(p.t("/notify-channels"))["items"] == []
    assert [c["id"] for c in p.api.get(url)["items"]] == [channel["id"]]
    p.api.post(url, {**base, "name": "ops", "subscriptions": []}, expect=409)  # names unique
    p.api.call("PATCH", f"{url}/{channel['id']}", 200, json={"name": "ops2"})
    p.api.post(f"{url}/{channel['id']}/test", expect=200)
    assert len(receiver.requests) == 1
    # Platform administrators only.
    plain = p.new_api()
    plain.client.cookies.clear()
    plain.get(url, expect=401)
    p.api.call("DELETE", f"{url}/{channel['id']}", 204)
    assert p.api.get(url)["items"] == []


def test_worker_offline_and_recovered_req_ntf_01(p: Platform, receiver: Receiver) -> None:
    _channel(p, receiver)
    worker, client = _worker(p, "w1")
    _worker(p, "never-seen")  # never seen: nothing to miss
    _beat(client)
    assert _check(p) == 0
    later = utcnow() + timedelta(minutes=6)
    assert _check(p, later) == 1
    (sent,) = _sent(p, receiver)
    assert (sent["event"], sent["worker"]) == ("worker_offline", "w1")
    assert _check(p, later + timedelta(minutes=1)) == 0  # told once
    _beat(client)
    assert _check(p) == 1
    (sent,) = _sent(p, receiver)
    assert (sent["event"], sent["worker_id"]) == ("worker_recovered", worker["id"])
    assert _states(p, "worker_offline") == 0

    # A disabled worker's state goes untold.
    assert _check(p, utcnow() + timedelta(minutes=6)) == 1
    _sent(p, receiver)
    p.api.call("PATCH", f"/api/v1/admin/workers/{worker['id']}", 200, json={"status": "disabled"})
    assert _check(p) == 0 and _states(p, "worker_offline") == 0
    assert _sent(p, receiver) == []


def test_builtin_worker_is_not_watched_req_ntf_01(p: Platform, receiver: Receiver) -> None:
    _channel(p, receiver)
    p.agent.run_once()  # the builtin worker is seen
    assert _check(p, utcnow() + timedelta(minutes=6)) == 0


def test_worker_incompatible_req_nfr_06(p: Platform, receiver: Receiver) -> None:
    _channel(p, receiver)
    worker, client = _worker(p, "old")
    http = p.new_api().client
    for version in ("0", "99"):
        headers = {"Authorization": f"Bearer {worker['token']}", PROTOCOL_HEADER: version}
        response = http.post("/worker/v1/heartbeat", json={"version": "0.1"}, headers=headers)
        assert response.status_code == 426
    sent = _sent(p, receiver)
    assert [(n["event"], n["worker"]) for n in sent] == [("worker_incompatible", "old")] * 2
    assert "99" in "\n".join(sent[1]["lines"])
    # Told once per version; an unknown token only gets the 426.
    headers = {"Authorization": f"Bearer {worker['token']}", PROTOCOL_HEADER: "99"}
    assert (
        http.post("/worker/v1/heartbeat", json={"version": "0.1"}, headers=headers).status_code
        == 426
    )
    nobody = {"Authorization": "Bearer nope", PROTOCOL_HEADER: "99"}
    assert http.post("/worker/v1/heartbeat", json={}, headers=nobody).status_code == 426
    assert _sent(p, receiver) == []
    with p.app.state.sessionmaker() as db:
        refused = db.get(Worker, worker["id"])
        assert refused is not None and refused.last_seen_at is None  # not counted as seen
    assert _states(p, "worker_incompatible") == 1
    # Never served, yet still refused: the check keeps the state, so no repeat notice.
    assert _check(p) == 0 and _states(p, "worker_incompatible") == 1
    response = http.post("/worker/v1/heartbeat", json={"version": "0.1"}, headers=headers)
    assert response.status_code == 426 and _sent(p, receiver) == []

    # After the quiet period the notice says how many were held back.
    with p.app.state.sessionmaker() as db:
        db.execute(
            update(NotifyState)
            .where(NotifyState.event == "worker_incompatible")
            .values(last_sent_at=utcnow() - timedelta(days=2))
        )
        db.commit()
    response = http.post("/worker/v1/heartbeat", json={"version": "0.1"}, headers=headers)
    assert response.status_code == 426
    (again,) = _sent(p, receiver)
    assert "上次通知后又发生 2 次。" in again["lines"]

    # Refused, not gone: no worker_offline. Served again: the state clears untold.
    _set_seen(p, worker["id"], utcnow() - timedelta(days=3))
    assert _check(p) == 0 and _states(p, "worker_offline") == 0
    _beat(client)
    assert _check(p) == 0 and _states(p, "worker_incompatible") == 0
    assert _sent(p, receiver) == []
    # An absurd version still fits the fault fingerprint (PostgreSQL varchar(64)).
    huge = {"Authorization": f"Bearer {worker['token']}", PROTOCOL_HEADER: "9" * 200}
    response = http.post("/worker/v1/heartbeat", json={"version": "x"}, headers=huge)
    assert response.status_code == 426
    assert [n["event"] for n in _sent(p, receiver)] == ["worker_incompatible"]


@pytest.mark.parametrize("version", sorted(SUPPORTED_PROTOCOL_VERSIONS))
def test_supported_protocol_versions_req_nfr_06(p: Platform, version: int) -> None:
    """Every supported version (N and N-1) is served."""
    worker, _ = _worker(p, "w")
    headers = {"Authorization": f"Bearer {worker['token']}", PROTOCOL_HEADER: str(version)}
    response = p.new_api().client.post(
        "/worker/v1/heartbeat", json={"version": "x"}, headers=headers
    )
    assert response.status_code == 200
    claim = p.new_api().client.post("/worker/v1/claim", json={"max_runs": 1}, headers=headers)
    assert claim.status_code == 200


def test_no_available_worker_req_exe_04(
    p: Platform, git_server: GitHttpServer, receiver: Receiver
) -> None:
    _channel(p, receiver)
    job, _ = _job(p, git_server)
    _builtin_offline(p)
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert _run(p, run_id)["queue_reason"] == "no_worker"
    assert _check(p) == 0  # not waiting long yet
    later = utcnow() + timedelta(minutes=11)
    assert _check(p, later) == 1
    (sent,) = _sent(p, receiver)
    assert sent["event"] == "no_available_worker"
    assert "internal：1 个运行" in sent["lines"]
    assert _check(p, later) == 0  # told once
    # A worker for the zone comes: the state clears without a notification.
    _, client = _worker(p, "w", [_zone(p)])
    _beat(client)
    assert _check(p) == 0 and _states(p, "no_available_worker") == 0
    assert _run(p, run_id)["queue_reason"] == "waiting"


def test_no_available_worker_by_zone_combination_req_exe_04(
    p: Platform, git_server: GitHttpServer, receiver: Receiver
) -> None:
    """Every zone covered, but no worker covers both of a run's (design §10.5)."""
    _channel(p, receiver, ["no_available_worker"])
    _, setup = _job(p, git_server)
    internal = _zone(p)
    dmz = p.api.post("/api/v1/admin/zones", {"name": "dmz"}, expect=201)["id"]
    flow = {"source_zone_id": internal, "target_zone_id": dmz, "policy": "allow"}
    p.api.put("/api/v1/admin/zone-flow-policies", flow)
    server = p.api.post(
        "/api/v1/admin/git-servers",
        {
            "name": "dmz-git",
            "provider": "generic",
            "http_url": git_server.url,
            "zone_id": dmz,
            "default_access": "write",
        },
        expect=201,
    )
    cred = p.api.post(
        p.t("/credentials"),
        {"name": "dmz", "git_server_id": server["id"], "username": "u", "secret": "s"},
        expect=201,
    )
    git_server.create_repo("t2")
    target = {
        "name": "t2",
        "role": "target",
        "git_server_id": server["id"],
        "repo_path": "t2.git",
        "credential_id": cred["id"],
    }
    both = p.api.post(
        p.t("/jobs"),
        {
            "name": "both",
            "remotes": [remote(setup, "source", "source", "src.git"), target],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]
    _builtin_offline(p)
    _beat(_worker(p, "in", [internal])[1])
    _beat(_worker(p, "out", [dmz])[1])
    run_id = p.api.post(p.t(f"/jobs/{both['id']}/sync"), {}, expect=202)["run_id"]
    assert _run(p, run_id)["queue_reason"] == "no_worker"
    with p.app.state.sessionmaker() as db:
        old = utcnow() - timedelta(minutes=11)
        db.execute(update(Run).where(Run.id == run_id).values(created_at=old))
        db.commit()
    # Two zone ids in the fingerprint: longer than varchar(64) unless digested.
    assert _check(p) == 1
    (sent,) = _sent(p, receiver)
    assert sent["event"] == "no_available_worker"
    assert any(
        line.endswith("：1 个运行") and "dmz" in line and "internal" in line
        for line in sent["lines"]
    )


def test_queue_reasons_req_exe_04(p: Platform, git_server: GitHttpServer) -> None:
    job, _ = _job(p, git_server)
    _builtin_offline(p)
    _, client = _worker(p, "w", [_zone(p)])
    _beat(client)
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert _run(p, run_id)["queue_reason"] == "waiting"
    assert [s.run_id for s in client.claim(1)] == [run_id]
    running = _run(p, run_id)
    assert running["status"] == "running" and running["queue_reason"] is None
    queued = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert _run(p, queued)["queue_reason"] == "job_busy"
    listed = {r["id"]: r for r in p.api.get(p.t("/runs"))["items"]}
    assert listed[queued]["queue_reason"] == "job_busy"
    admin = {r["id"]: r for r in p.api.get("/api/v1/admin/runs")["items"]}
    assert admin[queued]["queue_reason"] == "job_busy"
    with p.app.state.sessionmaker() as db:
        future = utcnow() + timedelta(minutes=5)
        db.execute(update(Run).where(Run.id == queued).values(not_before=future))
        db.commit()
    assert _run(p, queued)["queue_reason"] == "scheduled"


def test_affinity_prefers_last_worker_req_exe_04(p: Platform, git_server: GitHttpServer) -> None:
    """Design §9.3: a new run waits 30 s for the online worker that ran the job last."""
    job, _ = _job(p, git_server)
    _builtin_offline(p)
    zone = _zone(p)
    first, a = _worker(p, "a", [zone])
    _, b = _worker(p, "b", [zone])
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert [s.run_id for s in a.claim(1)] == [run_id]
    with p.app.state.sessionmaker() as db:  # the run ends; the next one prefers a
        db.execute(update(Run).where(Run.id == run_id).values(status="succeeded"))
        db.commit()

    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    with p.app.state.sessionmaker() as db:
        run = db.get(Run, run_id)
        assert run is not None and run.preferred_worker_id == first["id"]
    assert b.claim(1) == []  # kept for a, which is online
    assert _run(p, run_id)["queue_reason"] == "waiting"
    _set_seen(p, first["id"], utcnow() - timedelta(minutes=2))
    assert [s.run_id for s in b.claim(1)] == [run_id]  # a is offline: no wait

    # Past the window anyone may take it, even with a online.
    with p.app.state.sessionmaker() as db:
        db.execute(update(Run).where(Run.id == run_id).values(status="succeeded"))
        db.commit()
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]  # prefers b
    _beat(b)
    assert a.claim(1) == []
    with p.app.state.sessionmaker() as db:
        old = utcnow() - timedelta(seconds=31)
        db.execute(update(Run).where(Run.id == run_id).values(created_at=old))
        db.commit()
    assert [s.run_id for s in a.claim(1)] == [run_id]


def test_affinity_window_starts_when_run_is_claimable_req_exe_04(
    p: Platform, git_server: GitHttpServer
) -> None:
    """Design §9.3: a run queued behind a running one waits for its worker once that ends."""
    job, _ = _job(p, git_server)
    _builtin_offline(p)
    zone = _zone(p)
    _, a = _worker(p, "a", [zone])
    _, b = _worker(p, "b", [zone])
    first = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    (spec,) = a.claim(1)
    queued = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    with p.app.state.sessionmaker() as db:  # queued long ago, behind a long run
        old = utcnow() - timedelta(minutes=5)
        db.execute(update(Run).where(Run.id == queued).values(created_at=old))
        db.commit()
    a.report(first, RunResultReport(lease_token=spec.lease_token))
    assert _run(p, queued)["queue_reason"] == "waiting"
    assert b.claim(1) == []  # kept for a, from when it became claimable
    assert [s.run_id for s in a.claim(1)] == [queued]
