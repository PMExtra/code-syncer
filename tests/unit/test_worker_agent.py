"""Worker run loop: the result of a run must reach the Server (REQ-AUD-03)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import (
    CredentialSpec,
    LeaseResponse,
    RemoteSpec,
    RunResultReport,
    RunSpec,
)
from code_syncer.worker import agent as agent_module
from code_syncer.worker.agent import WorkerAgent
from code_syncer.worker.client import LeaseLost, WorkerClient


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
