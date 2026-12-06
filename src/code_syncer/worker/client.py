"""HTTP client for the Worker protocol. Workers only make outbound calls (ADR-0002)."""

from __future__ import annotations

import ssl
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from code_syncer import __version__
from code_syncer.core.net import is_loopback_host
from code_syncer.core.protocol import (
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    ClaimRequest,
    ClaimResponse,
    CredentialTaskReport,
    HeartbeatRequest,
    LeaseRequest,
    LeaseResponse,
    LogRequest,
    ProbeReport,
    ProbeResultResponse,
    RunResultReport,
    RunResultResponse,
    RunSpec,
)


class LeaseLost(Exception):
    """The Server rejected our lease (409): abandon the run."""


class ProtocolError(Exception):
    """A successful response whose body is not the expected protocol message.

    For example a proxy's HTML page answered with 200. Callers treat it like an
    unreachable Server and try again later.
    """


def _parse[M: BaseModel](response: httpx.Response, model: type[M]) -> M:
    try:
        return model.model_validate(response.json())
    except (ValueError, ValidationError) as exc:  # JSONDecodeError is a ValueError
        raise ProtocolError(
            f"unexpected {response.status_code} response to {response.request.url.path}: "
            f"{type(exc).__name__}"
        ) from exc


class WorkerClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        http: httpx.Client | None = None,
        verify: ssl.SSLContext | bool = True,
        tls_mode: str | None = None,
        local: bool = False,
    ) -> None:
        # Proxy settings in the environment are meant for reaching git servers. A Server
        # on this machine must be dialled directly: httpx would otherwise hand the request,
        # token included, to the proxy, which cannot reach a loopback address anyway.
        direct = local or is_loopback_host(urlsplit(base_url).hostname or "")
        self._http = http or httpx.Client(
            base_url=base_url, timeout=30.0, verify=verify, trust_env=not direct
        )
        self.tls_mode = tls_mode
        self._headers = {"Authorization": f"Bearer {token}", PROTOCOL_HEADER: str(PROTOCOL_VERSION)}

    def close(self) -> None:
        self._http.close()

    def _post(self, path: str, body: object) -> httpx.Response:
        payload = body.model_dump(mode="json") if hasattr(body, "model_dump") else body
        response = self._http.post(path, json=payload, headers=self._headers)
        if response.status_code == 409:
            raise LeaseLost(response.text)
        response.raise_for_status()
        return response

    def heartbeat(self, running: int) -> None:
        self._post(
            "/worker/v1/heartbeat",
            HeartbeatRequest(version=__version__, running=running, tls_verify=self.tls_mode),
        )

    def claim(self, max_runs: int) -> list[RunSpec]:
        return self.claim_work(max_runs, 0).runs

    def claim_work(
        self, max_runs: int, max_probes: int, max_credential_tasks: int = 0
    ) -> ClaimResponse:
        """Runs, polling probes (design §9.5) and credential tasks (§11.1) in one request."""
        response = self._post(
            "/worker/v1/claim",
            ClaimRequest(
                max_runs=max_runs,
                max_probes=max_probes,
                max_credential_tasks=max_credential_tasks,
            ),
        )
        return _parse(response, ClaimResponse)

    def report_credential_task(self, task_id: str, report: CredentialTaskReport) -> None:
        self._post(f"/worker/v1/credential-tasks/{task_id}/result", report)

    def report_probe(self, job_id: str, report: ProbeReport) -> ProbeResultResponse:
        response = self._post(f"/worker/v1/probes/{job_id}/result", report)
        return _parse(response, ProbeResultResponse)

    def renew(self, run_id: str, lease_token: str) -> LeaseResponse:
        response = self._post(
            f"/worker/v1/runs/{run_id}/lease", LeaseRequest(lease_token=lease_token)
        )
        return _parse(response, LeaseResponse)

    def log(self, run_id: str, lease_token: str, text: str) -> None:
        self._post(f"/worker/v1/runs/{run_id}/log", LogRequest(lease_token=lease_token, text=text))

    def report(self, run_id: str, report: RunResultReport) -> RunResultResponse:
        response = self._post(f"/worker/v1/runs/{run_id}/result", report)
        return _parse(response, RunResultResponse)
