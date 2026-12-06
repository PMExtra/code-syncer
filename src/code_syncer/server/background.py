"""Background loop of the Server: lease reaping and scheduled reconciles."""

from __future__ import annotations

import logging
import threading

from sqlalchemy.orm import Session, sessionmaker

from code_syncer.server.config import Settings
from code_syncer.server.services.probes import schedule_reconciles
from code_syncer.server.services.runs import reap_expired_leases

log = logging.getLogger(__name__)


class BackgroundLoop:
    def __init__(self, factory: sessionmaker[Session], settings: Settings) -> None:
        self._factory = factory
        self._settings = settings
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="background-loop", daemon=True)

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

    def _run(self) -> None:
        while not self._stop.wait(self._settings.reaper_interval_seconds):
            try:
                self.tick()
            except Exception:
                log.exception("background tick failed")
