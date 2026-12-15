"""Background loop of the Server: lease reaping, scheduled reconciles and clean-up."""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy.orm import Session, sessionmaker

from code_syncer.server.config import Settings
from code_syncer.server.services import credential_events, worker_ops
from code_syncer.server.services.probes import schedule_reconciles
from code_syncer.server.services.retention import CleanupReport, run_cleanup
from code_syncer.server.services.runs import reap_expired_leases

log = logging.getLogger(__name__)

CLEANUP_RETRY_SECONDS = 600.0  # after a failed clean-up
WORKER_CHECK_SECONDS = 60.0


class BackgroundLoop:
    def __init__(self, factory: sessionmaker[Session], settings: Settings) -> None:
        self._factory = factory
        self._settings = settings
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="background-loop", daemon=True)
        self._next_cleanup = time.monotonic() + settings.cleanup_delay_seconds
        self._cleanup_step = 0  # where the unfinished clean-up carries on
        self._next_expiry_check = time.monotonic()
        # Workers could not reach a stopped Server: give them time to come back first.
        self._next_worker_check = time.monotonic() + worker_ops.OFFLINE_AFTER.total_seconds()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    def tick(self) -> None:
        with self._factory() as db:
            reaped = reap_expired_leases(db, self._settings)
            if reaped:
                log.warning("reclaimed %d run(s) with expired leases", reaped)
            queued = schedule_reconciles(db)
            if queued:
                log.info("queued %d scheduled reconcile run(s)", queued)
        self.cleanup_if_due()
        self.expiry_check_if_due()
        self.worker_check_if_due()

    def worker_check_if_due(self) -> None:
        """Workers gone quiet or back and runs nobody can take, once a minute (§10.5)."""
        now = time.monotonic()
        if now < self._next_worker_check:
            return
        self._next_worker_check = now + WORKER_CHECK_SECONDS
        try:
            with self._factory() as db:
                told = worker_ops.check(db, self._settings)
        except Exception:
            log.exception("worker check failed")
            return
        if told:
            log.info("queued %d platform event(s)", told)

    def expiry_check_if_due(self) -> None:
        """Credential expiry reminders, once an interval (design §11.2)."""
        now = time.monotonic()
        if now < self._next_expiry_check:
            return
        self._next_expiry_check = now + self._settings.expiry_check_interval_seconds
        try:
            with self._factory() as db:
                told = credential_events.check_expiring(db, self._settings)
        except Exception:
            log.exception("credential expiry check failed")
            return
        if told:
            log.info("queued %d credential expiry reminder(s)", told)

    def cleanup_if_due(self) -> None:
        """Runs the retention clean-up a slice at a time (design §14.3).

        Each tick spends at most the budget; an unfinished clean-up carries on next tick
        from the step it stopped at (also after an error), and the next one starts an
        interval after the last one finished.
        """
        now = time.monotonic()
        if now < self._next_cleanup:
            return
        report = CleanupReport(next_step=self._cleanup_step)
        try:
            with self._factory() as db:
                run_cleanup(
                    db,
                    self._settings,
                    deadline=now + self._settings.cleanup_budget_seconds,
                    start=self._cleanup_step,
                    report=report,
                )
        except Exception:
            log.exception("retention clean-up failed")
            self._cleanup_step = report.next_step
            self._next_cleanup = now + CLEANUP_RETRY_SECONDS
            return
        if report.deleted:
            log.info("retention clean-up deleted %s", report.deleted)
        self._cleanup_step = report.next_step
        if report.done:
            self._next_cleanup = time.monotonic() + self._settings.cleanup_interval_seconds

    def _run(self) -> None:
        while not self._stop.wait(self._settings.reaper_interval_seconds):
            try:
                self.tick()
            except Exception:
                log.exception("background tick failed")
