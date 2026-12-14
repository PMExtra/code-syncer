"""Worker run loop: the result of a run must reach the Server (REQ-AUD-03)."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from code_syncer.core.errors import ErrorCode
from code_syncer.core.plan import Action, ItemStatus
from code_syncer.core.protocol import (
    ClaimResponse,
    CredentialSpec,
    CredentialTaskSpec,
    LeaseResponse,
    ProbeSpec,
    RefResultReport,
    RemoteSpec,
    RunResultReport,
    RunSpec,
)
from code_syncer.worker import agent as agent_module
from code_syncer.worker.agent import WorkerAgent
from code_syncer.worker.client import LeaseLost, ProtocolError, WorkerClient


class FakeClient:
    """Stands in for the Server; ``failures`` are raised by successive report calls."""

    def __init__(self, failures: list[Exception]) -> None:
        self.failures = failures
        self.reports: list[RunResultReport] = []
        self.report_calls = 0
        self.logs: list[str] = []

    def renew(self, run_id: str, lease_token: str) -> LeaseResponse:
        return LeaseResponse(lease_expires_in=60, cancel=False)

    def log(self, run_id: str, lease_token: str, text: str) -> None:
        self.logs.append(text)

    def report(self, run_id: str, report: RunResultReport) -> None:
        self.report_calls += 1
        if self.failures:
            raise self.failures.pop(0)
        self.reports.append(report)


def _spec() -> RunSpec:
    cred = CredentialSpec(kind="token", username="u", secret="s3cret-value")
    remotes = [
        RemoteSpec(
            id=i, role=role, name=i, url="https://h/x.git", provider="generic", credential=cred
        )
        for i, role in (("s", "source"), ("d", "target"))
    ]
    return RunSpec(
        run_id="run1",
        job_id="job1",
        revision=1,
        dry_run=False,
        scope=None,
        remotes=remotes,
        rules=[],
        lease_token="lease",
        lease_seconds=60,
        timeout_seconds=60,
    )


def _agent(client: FakeClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WorkerAgent:
    class Executor:
        def __init__(self, spec: RunSpec, *_: Any) -> None:
            self.spec = spec

        def execute(self) -> RunResultReport:
            return RunResultReport(lease_token=self.spec.lease_token)

    monkeypatch.setattr(agent_module, "RunExecutor", Executor)
    agent = WorkerAgent(client, tmp_path)  # type: ignore[arg-type]
    agent.report_retry_max_seconds = 0.01
    return agent


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://server/result")
    return httpx.HTTPStatusError(
        "error", request=request, response=httpx.Response(status, request=request)
    )


def test_result_is_retried_until_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient([httpx.ConnectError("server restarting"), _status_error(503)])
    _agent(client, tmp_path, monkeypatch).execute(_spec())
    assert client.report_calls == 3 and len(client.reports) == 1
    assert "run run1" in "".join(client.logs)


def test_result_retry_stops_when_the_lease_is_lost_or_the_report_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = FakeClient([httpx.ConnectError("down"), LeaseLost("gone")])
    _agent(lost, tmp_path, monkeypatch).execute(_spec())
    assert lost.report_calls == 2 and lost.reports == []

    refused = FakeClient([_status_error(422), httpx.ConnectError("never reached")])
    _agent(refused, tmp_path, monkeypatch).execute(_spec())
    assert refused.report_calls == 1


def test_scratch_space_failure_is_reported_not_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient([])
    agent = _agent(client, tmp_path, monkeypatch)

    def no_space(*_: Any, **__: Any) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("tempfile.mkdtemp", no_space)
    agent.execute(_spec())
    assert [r.error_code for r in client.reports] == [ErrorCode.INTERNAL_ERROR]


def test_result_retry_is_bounded_when_the_server_keeps_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient([_status_error(500) for _ in range(1000)])
    agent = _agent(client, tmp_path, monkeypatch)
    agent.report_give_up_seconds = 0.05
    agent.execute(_spec())  # returns: the lease is left to expire
    assert 1 <= client.report_calls < 1000 and client.reports == []


def test_canceled_result_is_retried_like_any_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient error must not turn a canceled run into an expired lease and a retry."""
    client = FakeClient([_status_error(502), httpx.ConnectError("restarting")])
    agent = _agent(client, tmp_path, monkeypatch)
    spec = _spec()
    report = RunResultReport(lease_token=spec.lease_token, canceled=True)
    run_log = agent_module._RunLog(client, spec, [])  # type: ignore[arg-type]
    agent._deliver(spec, report, run_log, threading.Event())
    assert client.report_calls == 3 and client.reports == [report]


def test_local_server_is_dialled_without_the_environment_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design §8.7 keeps proxy variables for git; they must not capture Worker traffic."""
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    def trusts_env(url: str, **kwargs: Any) -> bool:
        client = WorkerClient(url, "token", **kwargs)
        try:
            return client._http.trust_env
        finally:
            client.close()

    assert not trusts_env("http://127.0.0.1:8080")
    assert not trusts_env("http://localhost:8080")
    assert not trusts_env("http://192.168.1.10:8080", local=True)  # built-in worker
    assert trusts_env("https://sync.example.com")


def _client(handler: Any) -> WorkerClient:
    http = httpx.Client(base_url="http://server", transport=httpx.MockTransport(handler))
    return WorkerClient("http://server", "tok", http=http)


def test_unexpected_success_body_is_a_protocol_error() -> None:
    """A proxy page answered with 200 is not a claim response (M1 leftover 6)."""
    client = _client(lambda request: httpx.Response(200, text="<html>portal</html>"))
    with pytest.raises(ProtocolError, match="200 response to /worker/v1/claim"):
        client.claim(1)
    wrong_shape = _client(lambda request: httpx.Response(200, json={"runs": "none"}))
    with pytest.raises(ProtocolError):
        wrong_shape.renew("run1", "lease")


def test_claim_loop_survives_unexpected_responses(tmp_path: Path) -> None:
    claims: list[int] = []
    stop = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/claim"):
            claims.append(1)
            if len(claims) == 1:
                return httpx.Response(200, text="<html>portal</html>")
            if len(claims) == 2:
                raise RuntimeError("something nobody expected")
            stop.set()
            return httpx.Response(200, json={"runs": []})
        return httpx.Response(200, json={"status": "active"})

    agent = WorkerAgent(_client(handler), tmp_path, poll_seconds=0.01)
    loop = threading.Thread(target=agent.run_forever, args=(stop,), daemon=True)
    loop.start()
    loop.join(timeout=10)
    assert not loop.is_alive() and len(claims) >= 3  # it kept claiming until stopped


def test_result_with_a_garbled_reply_is_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxy page answered with 200 has not delivered the result (REQ-AUD-03)."""
    client = FakeClient([ProtocolError("garbled")])
    _agent(client, tmp_path, monkeypatch).execute(_spec())
    assert client.report_calls == 2 and len(client.reports) == 1

    # If the Server had taken it after all, the repeat is refused and the loop ends.
    accepted = FakeClient([ProtocolError("garbled"), LeaseLost("already reported")])
    _agent(accepted, tmp_path, monkeypatch).execute(_spec())
    assert accepted.report_calls == 2


def test_claimed_run_that_cannot_be_started_gives_its_slot_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = threading.Event()

    class Client:
        def heartbeat(self, running: int) -> None:
            pass

        def claim_work(
            self, max_runs: int, max_probes: int, max_credential_tasks: int = 0
        ) -> ClaimResponse:
            stop.set()
            return ClaimResponse(runs=[_spec()])

    class BrokenPool:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def __enter__(self) -> BrokenPool:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def submit(self, *_: Any) -> None:
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(agent_module, "ThreadPoolExecutor", BrokenPool)
    agent = WorkerAgent(Client(), tmp_path, poll_seconds=0.01)  # type: ignore[arg-type]
    agent.run_forever(stop)
    assert agent._active == 0


def test_garbled_replies_that_never_reach_the_server_stay_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Only a 409 from the Server suggests the result was stored; a timeout does not."""
    client = FakeClient([ProtocolError("garbled"), LeaseLost("already reported")])
    agent = _agent(client, tmp_path, monkeypatch)
    with caplog.at_level("INFO"):
        agent.execute(_spec())
    assert "result likely stored" in caplog.text and "abandoned" not in caplog.text

    caplog.clear()
    lost = threading.Event()

    class GarbledThenKeeperGivesUp(FakeClient):
        def report(self, run_id: str, report: RunResultReport) -> None:
            self.report_calls += 1
            lost.set()  # meanwhile, the lease keeper's renewals timed out
            raise ProtocolError("garbled")

    stuck = GarbledThenKeeperGivesUp([])
    stuck_agent = _agent(stuck, tmp_path, monkeypatch)
    with caplog.at_level("INFO"):
        stuck_agent._deliver(_spec(), RunResultReport(lease_token="lease"), _NoLog(), lost)  # type: ignore[arg-type]
    assert stuck.report_calls == 1
    assert "abandoned run run1: lease lost" in caplog.text
    assert "likely stored" not in caplog.text


class _NoLog:
    def flush(self) -> None:
        pass


def test_stopping_the_worker_interrupts_runs_and_reports_them_retryable_req_nfr_02(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design §9.3: on shutdown the runs' git processes end at once; what was already
    pushed is still reported, and the run fails retryably instead of as canceled."""
    started = threading.Event()

    class Executor:
        def __init__(self, spec: RunSpec, _cache: Path, git: Any) -> None:
            self.spec, self.control = spec, git.control

        def execute(self) -> RunResultReport:
            started.set()
            assert self.control.cancel.wait(30)
            done = RefResultReport(
                target_remote_id="d",
                rule_key="r",
                source_ref="refs/heads/a",
                source_sha="1" * 40,
                target_ref="refs/heads/a",
                old_sha="2" * 40,
                new_sha="1" * 40,
                action=Action.FORCE_UPDATE,
                status=ItemStatus.SUCCESS,
            )
            cut = done.model_copy(
                update={
                    "target_ref": "refs/heads/b",
                    "status": ItemStatus.FAILED,
                    "reason_code": ErrorCode.CANCELED,
                }
            )
            return RunResultReport(
                lease_token=self.spec.lease_token,
                canceled=True,
                error_code=ErrorCode.CANCELED,
                ref_results=[done, cut],
            )

    client = FakeClient([])
    monkeypatch.setattr(agent_module, "RunExecutor", Executor)
    agent = WorkerAgent(client, tmp_path)  # type: ignore[arg-type]
    run = threading.Thread(target=agent.execute, args=(_spec(),))
    run.start()
    assert started.wait(10)
    agent.stop_runs()
    run.join(10)
    assert not run.is_alive()
    [report] = client.reports
    assert not report.canceled and report.error_code is ErrorCode.LEASE_EXPIRED
    assert [(r.status, r.reason_code) for r in report.ref_results] == [
        (ItemStatus.SUCCESS, None),
        (ItemStatus.FAILED, ErrorCode.LEASE_EXPIRED),
    ]

    # A run that starts after the stop is canceled at once.
    late = threading.Thread(target=agent.execute, args=(_spec(),))
    late.start()
    late.join(10)
    assert not late.is_alive() and len(client.reports) == 2


def test_stopping_cuts_result_retries_short_req_nfr_02(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run already retrying its report does not hold a stopping worker for the full
    retry window (design §9.3)."""
    client = FakeClient([_status_error(503) for _ in range(10_000)])
    agent = _agent(client, tmp_path, monkeypatch)
    monkeypatch.setattr(agent_module, "STOP_REPORT_SECONDS", 0.2)
    run = threading.Thread(target=agent.execute, args=(_spec(),))
    run.start()
    while client.report_calls < 2:
        time.sleep(0.01)
    agent.stop_runs()
    run.join(5)
    assert not run.is_alive() and client.reports == []


def test_stopping_the_worker_ends_probes_and_credential_tasks_req_nfr_02(tmp_path: Path) -> None:
    """Design §9.3: a probe or credential check stuck on a server that never answers
    does not hold a stopping worker until its own time limit; nothing is reported."""
    reported: list[str] = []

    class Client(FakeClient):
        def report_probe(self, job_id: str, report: Any) -> None:
            reported.append(job_id)

        def report_credential_task(self, task_id: str, report: Any) -> None:
            reported.append(task_id)

    with socket.create_server(("127.0.0.1", 0)) as silent:  # accepts, never answers
        source = RemoteSpec(
            id="s",
            role="source",
            name="s",
            url=f"http://127.0.0.1:{silent.getsockname()[1]}/x.git",
            provider="generic",
            credential=CredentialSpec(kind="token", username="u", secret="s3cret-value"),
        )
        probe = ProbeSpec(
            job_id="job1", revision=1, source=source, rules=[], lease_token="t", lease_seconds=120
        )
        task = CredentialTaskSpec(
            task_id="task1",
            lease_token="t",
            lease_seconds=120,
            provider="generic",
            base_url="http://127.0.0.1",
            credential=source.credential,
            remote=source,
        )
        agent = WorkerAgent(Client([]), tmp_path)  # type: ignore[arg-type]
        work = [
            threading.Thread(target=agent.probe, args=(probe,)),
            threading.Thread(target=agent.credential_task, args=(task,)),
        ]
        for thread in work:
            thread.start()
        silent.settimeout(20)
        # Both gits have connected and are waiting for an answer that never comes.
        held = [silent.accept()[0] for _ in work]
        started = time.monotonic()
        agent.stop_runs()
        for thread in work:
            thread.join(10)
        assert not any(thread.is_alive() for thread in work)
        assert time.monotonic() - started < 10 and reported == []

        # Work that starts after the stop ends at once, unreported as well.
        agent.probe(probe)
        agent.credential_task(task.model_copy(update={"inspect_token": True}))
        assert reported == []
        for connection in held:
            connection.close()


def test_a_slot_is_given_back_once_req_nfr_02(tmp_path: Path) -> None:
    """Ctrl+C can interrupt ``submit`` after the work was queued: the failed submit and
    the queued work both give the slot back, and the count must drop only once."""
    agent = WorkerAgent(object(), tmp_path)  # type: ignore[arg-type]
    agent._active = 1
    slot = agent_module._Slot(agent, "_active")
    slot.release()
    slot.release()
    assert agent._active == 0
