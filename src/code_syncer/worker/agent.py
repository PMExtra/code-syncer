"""Worker main loop: claim, execute with lease keep-alive, report."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import CredentialTaskSpec, ProbeSpec, RunResultReport, RunSpec
from code_syncer.core.redact import redact
from code_syncer.worker.client import LeaseLost, ProtocolError, WorkerClient
from code_syncer.worker.credential_task import run_credential_task
from code_syncer.worker.executor import RunExecutor
from code_syncer.worker.git import IS_WINDOWS, Control, GitSession, Scratch
from code_syncer.worker.probe import run_probe

log = logging.getLogger(__name__)


class _RunLog:
    """Buffers redacted log lines and ships them in chunks under the run's lease."""

    def __init__(self, client: WorkerClient, spec: RunSpec, secrets: list[str]) -> None:
        self._client = client
        self._spec = spec
        self._secrets = secrets
        self._lines: list[str] = []
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock:
            self._lines.append(f"{stamp} {redact(line, self._secrets)}\n")

    def flush(self) -> None:
        with self._lock:
            lines, self._lines = self._lines, []
        if not lines:
            return
        try:
            self._client.log(self._spec.run_id, self._spec.lease_token, "".join(lines))
        except httpx.HTTPError:
            with self._lock:  # keep them for the next attempt
                self._lines[:0] = lines
            raise


# How long a stopping worker tries to deliver an interrupted run's result.
STOP_REPORT_SECONDS = 10.0
STOPPED = "worker stopped during the run"


def _interrupted(report: RunResultReport) -> RunResultReport:
    """A run cut short by the worker's shutdown: refs already pushed keep their results,
    the rest fail retryably like an expired lease, and the Server retries (§9.3)."""
    results = [
        r.model_copy(update={"reason_code": ErrorCode.LEASE_EXPIRED, "message": STOPPED})
        if r.reason_code == ErrorCode.CANCELED
        else r
        for r in report.ref_results
    ]
    return report.model_copy(
        update={
            "canceled": False,
            "error_code": ErrorCode.LEASE_EXPIRED,
            "error_message": STOPPED,
            "ref_results": results,
        }
    )


class WorkerAgent:
    def __init__(
        self,
        client: WorkerClient,
        cache_root: Path,
        *,
        max_concurrency: int = 4,
        max_probes: int = 4,
        max_credential_tasks: int = 2,
        poll_seconds: float = 2.0,
    ) -> None:
        self.client = client
        self.cache_root = cache_root
        # Windows: run directories under the worker's own directory, whose path the
        # installer keeps free of spaces, not under the user's temp dir (design §8.10).
        self._scratch = Scratch(cache_root / "tmp") if IS_WINDOWS else None
        self.scratch = self._scratch.path if self._scratch is not None else None
        self.max_concurrency = max_concurrency
        self.max_probes = max_probes  # concurrent polling probes, apart from runs
        self.max_credential_tasks = max_credential_tasks  # inspections, connection tests
        self.poll_seconds = poll_seconds
        self.report_retry_max_seconds = 30.0
        self.report_give_up_seconds = 300.0
        self._active = 0
        self._probing = 0
        self._checking = 0
        self._lock = threading.Lock()
        # Cancellation of the work in progress (runs, probes, credential tasks), to stop
        # it on shutdown.
        self._cancels: dict[int, threading.Event] = {}
        self._stopping = threading.Event()
        self._stop_deadline = 0.0  # after a stop, result delivery gives up at this time

    def run_once(self) -> int:
        """Claim and execute runs synchronously; returns how many ran."""
        specs = self.client.claim(self.max_concurrency)
        for spec in specs:
            self.execute(spec)
        return len(specs)

    def probe_once(self) -> int:
        """Claim and run polling probes synchronously; returns how many ran."""
        probes = self.client.claim_work(0, self.max_probes).probes
        for spec in probes:
            self.probe(spec)
        return len(probes)

    def credential_task_once(self) -> int:
        """Claim and run credential tasks synchronously; returns how many ran."""
        tasks = self.client.claim_work(0, 0, self.max_credential_tasks).credential_tasks
        for spec in tasks:
            self.credential_task(spec)
        return len(tasks)

    def credential_task(self, spec: CredentialTaskSpec) -> None:
        """One check, reported once: someone is waiting for it, briefly (design §11.1)."""
        with self._stoppable(threading.Event()) as cancel:
            report = run_credential_task(spec, cancel, self.scratch)
        if report.error_code is ErrorCode.CANCELED:
            # Stopped half-way: there is no result, and the task's lease ends it (§9.3).
            log.warning("worker stopping: credential task %s dropped", spec.task_id)
            return
        try:
            self.client.report_credential_task(spec.task_id, report)
        except LeaseLost:
            log.info("credential task %s outlived its lease; dropped", spec.task_id)
        except (httpx.HTTPError, ProtocolError) as exc:
            log.warning("credential task report %s failed: %s", spec.task_id, exc)

    def probe(self, spec: ProbeSpec) -> None:
        """One probe, reported once: a lost report is retried an interval later."""
        with self._stoppable(threading.Event()) as cancel:
            report = run_probe(spec, cancel, self.scratch)
        if report.error_code is ErrorCode.CANCELED:
            # Stopped half-way: nothing to report, the next interval probes again (§9.3).
            log.warning("worker stopping: probe of job %s dropped", spec.job_id)
            return
        try:
            self.client.report_probe(spec.job_id, report)
        except LeaseLost:
            log.info("probe of job %s outlived its lease; dropped", spec.job_id)
        except (httpx.HTTPError, ProtocolError) as exc:
            log.warning("probe report for job %s failed: %s", spec.job_id, exc)

    def run_forever(self, stop: threading.Event) -> None:
        try:
            self._run_forever(stop)
        finally:
            # Once the pools have finished every run, also after Ctrl+C. Should a second
            # Ctrl+C cut that wait short, the next worker to start removes what is left.
            with self._lock:
                idle = self._active == self._probing == self._checking == 0
            if self._scratch is not None and idle:
                self._scratch.close()

    def _run_forever(self, stop: threading.Event) -> None:
        last_heartbeat = 0.0
        with (
            ThreadPoolExecutor(self.max_concurrency, thread_name_prefix="run") as pool,
            ThreadPoolExecutor(max(1, self.max_probes), thread_name_prefix="probe") as probes,
            ThreadPoolExecutor(
                max(1, self.max_credential_tasks), thread_name_prefix="credential"
            ) as checks,
        ):
            try:
                while not stop.is_set():
                    try:
                        if time.monotonic() - last_heartbeat > 30:
                            self.client.heartbeat(self._active)
                            last_heartbeat = time.monotonic()
                        with self._lock:
                            free = self.max_concurrency - self._active
                            free_probes = self.max_probes - self._probing
                            free_checks = self.max_credential_tasks - self._checking
                        if free > 0 or free_probes > 0 or free_checks > 0:
                            work = self.client.claim_work(
                                max(free, 0), max(free_probes, 0), max(free_checks, 0)
                            )
                            for spec in work.runs:
                                with self._lock:
                                    self._active += 1
                                try:
                                    pool.submit(self._execute_counted, spec)
                                except BaseException:
                                    with self._lock:  # never ran: give its slot back
                                        self._active -= 1
                                    raise
                            for probe in work.probes:
                                with self._lock:
                                    self._probing += 1
                                try:
                                    probes.submit(self._probe_counted, probe)
                                except BaseException:
                                    with self._lock:
                                        self._probing -= 1
                                    raise
                            for task in work.credential_tasks:
                                with self._lock:
                                    self._checking += 1
                                try:
                                    checks.submit(self._credential_task_counted, task)
                                except BaseException:
                                    with self._lock:
                                        self._checking -= 1
                                    raise
                    except (httpx.HTTPError, LeaseLost, ProtocolError) as exc:
                        log.warning("server unreachable: %s", exc)
                    except Exception:
                        # Whatever goes wrong, the loop must outlive it: a worker that has
                        # quietly stopped claiming looks healthy but runs nothing.
                        log.exception("claim loop iteration failed")
                    stop.wait(self.poll_seconds)
            finally:
                # Leaving (stop or Ctrl+C): end the runs' git processes instead of
                # waiting for them; their leases expire and the Server retries them.
                self.stop_runs()

    def stop_runs(self) -> None:
        self._stop_deadline = time.monotonic() + STOP_REPORT_SECONDS
        self._stopping.set()
        with self._lock:
            cancels = list(self._cancels.values())
        for cancel in cancels:
            cancel.set()

    @contextmanager
    def _stoppable(self, cancel: threading.Event) -> Iterator[threading.Event]:
        """Have ``stop_runs`` set ``cancel``, also when the worker is stopping already."""
        with self._lock:
            self._cancels[id(cancel)] = cancel
        if self._stopping.is_set():  # registered after stop_runs took its snapshot
            cancel.set()
        try:
            yield cancel
        finally:
            with self._lock:
                self._cancels.pop(id(cancel), None)

    def _probe_counted(self, spec: ProbeSpec) -> None:
        try:
            self.probe(spec)
        except Exception:
            log.exception("probe of job %s failed unexpectedly", spec.job_id)
        finally:
            with self._lock:
                self._probing -= 1

    def _credential_task_counted(self, spec: CredentialTaskSpec) -> None:
        try:
            self.credential_task(spec)
        except Exception:
            log.exception("credential task %s failed unexpectedly", spec.task_id)
        finally:
            with self._lock:
                self._checking -= 1

    def _execute_counted(self, spec: RunSpec) -> None:
        try:
            self.execute(spec)
        except Exception:
            log.exception("run %s failed unexpectedly", spec.run_id)
        finally:
            with self._lock:
                self._active -= 1

    def execute(self, spec: RunSpec) -> None:
        secrets = [e.credential.secret for e in spec.remotes]
        control = Control(deadline=time.monotonic() + spec.timeout_seconds)
        run_log = _RunLog(self.client, spec, secrets)
        lost = threading.Event()
        refused = threading.Event()  # set with ``lost`` when the Server answered 409
        done = threading.Event()

        def keep_lease() -> None:
            interval = max(1.0, spec.lease_seconds / 3)
            renewed = time.monotonic()
            while not done.wait(interval):
                try:
                    lease = self.client.renew(spec.run_id, spec.lease_token)
                    renewed = time.monotonic()
                    if lease.cancel:
                        control.cancel.set()
                    run_log.flush()
                except LeaseLost:
                    refused.set()
                    lost.set()
                    control.cancel.set()
                    return
                except (httpx.HTTPError, ProtocolError) as exc:
                    log.warning("lease renewal failed for %s: %s", spec.run_id, exc)
                    if time.monotonic() - renewed > spec.lease_seconds:
                        # Unrenewed for a whole lease: the Server has given the run up.
                        lost.set()
                        control.cancel.set()
                        return

        # The lease is kept alive until the result is delivered, so that a Server restart
        # or network blip right after the push cannot lose the record of what changed.
        keeper = threading.Thread(target=keep_lease, name=f"lease-{spec.run_id}", daemon=True)
        keeper.start()
        try:
            with self._stoppable(control.cancel):
                report = self._run(spec, control, run_log, secrets)
            if self._stopping.is_set() and report.canceled:
                # Stopped by the worker's own shutdown, not by a cancel request: report
                # what was already pushed, as a retryable failure (design §9.3).
                log.warning("worker stopping: run %s interrupted", spec.run_id)
                self._deliver(spec, _interrupted(report), run_log, lost, refused)
                return
            self._deliver(spec, report, run_log, lost, refused)
        finally:
            done.set()
            keeper.join()

    def _run(
        self, spec: RunSpec, control: Control, run_log: _RunLog, secrets: list[str]
    ) -> RunResultReport:
        try:
            git = GitSession(control, run_log.write, secrets, self.scratch)
        except OSError as exc:
            log.exception("cannot prepare scratch space for run %s", spec.run_id)
            return RunResultReport(
                lease_token=spec.lease_token,
                error_code=ErrorCode.INTERNAL_ERROR,
                error_message=f"worker cannot prepare scratch space: {type(exc).__name__}",
            )
        try:
            run_log.write(f"run {spec.run_id} revision {spec.revision} scope {spec.scope or 'all'}")
            return RunExecutor(spec, self.cache_root, git).execute()
        finally:
            git.close()

    def _deliver(
        self,
        spec: RunSpec,
        report: RunResultReport,
        run_log: _RunLog,
        lost: threading.Event,
        refused: threading.Event | None = None,
    ) -> None:
        """Report the result, retrying with backoff while the lease is held.

        Retrying is bounded: when the Server keeps refusing the result, the lease is left
        to lapse and the Server fails the run itself, rather than the run staying
        ``running`` for as long as renewals succeed. A cancel request does not shorten
        this: the result of a canceled run needs delivering like any other.
        """
        give_up_at = time.monotonic() + self.report_give_up_seconds
        delay = 1.0
        garbled = False  # a 2xx reply we could not read: the result may have arrived
        refused = refused or threading.Event()
        while not lost.is_set():
            try:
                run_log.flush()
            except LeaseLost:
                refused.set()
                break
            except httpx.HTTPError as exc:  # the log must not hold back the result
                log.warning("log upload failed for %s: %s", spec.run_id, exc)
            try:
                self.client.report(spec.run_id, report)
                return
            except ProtocolError as exc:
                # Not necessarily the Server: a proxy may have answered 2xx without passing
                # the result on. Send it again; if the Server did take it, the next
                # attempt is refused with 409 and ends the loop.
                log.warning("result upload got an unexpected reply for %s: %s", spec.run_id, exc)
                garbled = True
            except LeaseLost:
                refused.set()
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    log.error("result of run %s refused: %s", spec.run_id, exc)
                    return
                log.warning("result upload failed for %s: %s", spec.run_id, exc)
            except httpx.HTTPError as exc:
                log.warning("result upload failed for %s: %s", spec.run_id, exc)
            deadline = give_up_at
            if self._stopping.is_set():  # a stopping worker gives results a short while
                deadline = min(deadline, self._stop_deadline)
            now = time.monotonic()
            if now >= deadline:
                log.error("giving up reporting run %s; its lease will expire", spec.run_id)
                return
            lost.wait(min(delay, self.report_retry_max_seconds, deadline - now))
            delay *= 2
        if garbled and refused.is_set():
            # The Server ended the lease itself, which it does when it stores a result.
            log.info(
                "run %s: lease ended after an unreadable reply; result likely stored", spec.run_id
            )
        else:
            log.warning("abandoned run %s: lease lost", spec.run_id)
