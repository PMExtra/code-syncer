"""Worker protocol endpoints /worker/v1/* (design §10.3)."""

from __future__ import annotations

import logging

from fastapi import APIRouter

from code_syncer.core.protocol import (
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
)
from code_syncer.server.deps import Db, LogsDep, SettingsDep, VaultDep, WorkerDep
from code_syncer.server.services import inspections as inspection_service
from code_syncer.server.services import probes as probe_service
from code_syncer.server.services import runs as run_service

log = logging.getLogger(__name__)

router = APIRouter(prefix="/worker/v1", tags=["worker"])


@router.post("/heartbeat")
def heartbeat(body: HeartbeatRequest, worker: WorkerDep, db: Db) -> dict[str, str]:
    worker.version = body.version
    worker.tls_verify = body.tls_verify[:20] if body.tls_verify else None
    db.commit()
    return {"status": worker.status}


@router.post("/claim")
def claim(
    body: ClaimRequest,
    worker: WorkerDep,
    db: Db,
    settings: SettingsDep,
    vault: VaultDep,
    logs: LogsDep,
) -> ClaimResponse:
    runs = run_service.claim(db, worker, body.max_runs, settings, vault, logs)
    db.commit()
    try:
        probes = probe_service.claim_probes(db, worker, body.max_probes, settings, vault)
    except Exception:
        if not runs:
            raise
        # The runs are claimed and committed: they must reach the worker regardless.
        log.exception("cannot lease probes; handing out the claimed runs alone")
        db.rollback()
        probes = []
    credential_tasks = inspection_service.claim(worker, body.max_credential_tasks)
    return ClaimResponse(runs=runs, probes=probes, credential_tasks=credential_tasks)


@router.post("/probes/{job_id}/result")
def report_probe(
    job_id: str, body: ProbeReport, worker: WorkerDep, db: Db, settings: SettingsDep
) -> ProbeResultResponse:
    del worker  # authenticates the call; the lease token names the probe
    triggered = probe_service.report_probe(db, job_id, body, settings)
    db.commit()
    return ProbeResultResponse(triggered=triggered)


@router.post("/credential-tasks/{task_id}/result", status_code=204)
def report_credential_task(
    task_id: str, body: CredentialTaskReport, worker: WorkerDep, db: Db, settings: SettingsDep
) -> None:
    del worker  # authenticates the call; the lease token names the task
    task, updated = inspection_service.report(db, task_id, body, settings)
    try:
        db.commit()
    except Exception:
        inspection_service.complete(task, body, updated=False)
        raise
    inspection_service.complete(task, body, updated=updated)


@router.post("/runs/{run_id}/lease")
def renew_lease(
    run_id: str, body: LeaseRequest, worker: WorkerDep, db: Db, settings: SettingsDep
) -> LeaseResponse:
    out = run_service.renew(db, worker, run_id, body.lease_token, settings)
    db.commit()
    return out


@router.post("/runs/{run_id}/log", status_code=204)
def append_log(run_id: str, body: LogRequest, worker: WorkerDep, db: Db, logs: LogsDep) -> None:
    run_service.append_log(db, worker, run_id, body.lease_token, body.text, logs)
    db.commit()


@router.post("/runs/{run_id}/result")
def report_result(
    run_id: str, body: RunResultReport, worker: WorkerDep, db: Db, settings: SettingsDep
) -> RunResultResponse:
    status = run_service.report_result(db, worker, run_id, body, settings)
    db.commit()
    return RunResultResponse(status=status)
