"""Data retention: the daily clean-up of history (REQ-AUD-07, design §14.3).

Every step deletes in batches and commits each one, so no transaction stays open for
long. A clean-up cut short by its time budget carries on later from the step it stopped
at, so that a step whose query alone outlasts the budget does not starve the later ones.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial

from sqlalchemy import ColumnElement, delete, exists, select, update
from sqlalchemy.orm import Session

from code_syncer.core.outcome import FINISHED, RunStatus
from code_syncer.core.plan import CHANGE_ACTIONS, Action, ItemStatus
from code_syncer.server.config import Settings
from code_syncer.server.models import (
    AuditLog,
    JobConfigRevision,
    NotifyOutbox,
    RefResult,
    RefState,
    Run,
    RunTrigger,
    SyncJob,
    utcnow,
)
from code_syncer.server.run_logs import RunLogStore

log = logging.getLogger(__name__)

BATCH = 1000
OUTBOX_KEPT = timedelta(days=7)  # sent or dropped notifications (design §14.3)


@dataclass
class CleanupReport:
    deleted: dict[str, int] = field(default_factory=dict)
    done: bool = True
    next_step: int = 0  # where an unfinished clean-up carries on

    def add(self, what: str, count: int) -> None:
        if count:
            self.deleted[what] = self.deleted.get(what, 0) + count


def run_cleanup(
    db: Session,
    settings: Settings,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    start: int = 0,
    report: CleanupReport | None = None,
) -> CleanupReport:
    """Deletes what is past its retention; stops early when ``deadline`` (monotonic) passes.

    Begins at step ``start``. ``done`` is False when time ran out before every step
    finished; ``next_step`` is then the step to carry on from. Pass ``report`` to learn
    the step that was under way when an exception escapes.
    """
    now = now or utcnow()
    policy = settings.retention
    logs = RunLogStore(settings.log_dir, settings.log_max_bytes)
    unchanged = now - timedelta(days=policy.unchanged_days)
    failed = now - timedelta(days=policy.failed_days)
    audit = now - timedelta(days=policy.audit_days)
    report = report or CleanupReport()

    # Ref results go by their own outcome, whatever their run did.
    # A failure counts first: a target that could not be listed fails as a ``noop``.
    troubled = RefResult.status.in_((ItemStatus.FAILED, ItemStatus.SKIPPED))
    results: list[tuple[ColumnElement[bool], datetime]] = [
        ((RefResult.action == Action.NOOP) & ~troubled, unchanged),
        (RefResult.status == ItemStatus.PLANNED, unchanged),
        (troubled, failed),
    ]
    if policy.changed_days is not None:
        succeeded = (RefResult.status == ItemStatus.SUCCESS) & RefResult.action.in_(CHANGE_ACTIONS)
        results.append((succeeded, now - timedelta(days=policy.changed_days)))

    steps: list[tuple[str, Callable[[], int]]] = [
        ("ref results", partial(_delete_results, db, cond, before)) for cond, before in results
    ]
    steps += [
        # Runs with nothing left to show for them.
        ("runs", partial(_delete_runs, db, logs, Run.status == RunStatus.FAILED, failed)),
        ("runs", partial(_delete_runs, db, logs, Run.status != RunStatus.FAILED, unchanged)),
        ("run logs", partial(_drop_logs, db, logs, now - timedelta(days=policy.log_days))),
        ("audit logs", partial(_delete_audit, db, audit)),
        ("config revisions", partial(_delete_revisions, db, audit)),
        ("notifications", partial(_delete_notifications, db, now - OUTBOX_KEPT)),
    ]

    for index in range(start, len(steps)):
        what, step = steps[index]
        report.next_step = index
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                report.done = False
                return report
            count = step()
            report.add(what, count)
            if count < BATCH:
                break
    report.next_step = 0
    return report


def _delete_results(db: Session, condition: ColumnElement[bool], before: datetime) -> int:
    ids = list(
        db.scalars(
            select(RefResult.id).where(condition, RefResult.scanned_at < before).limit(BATCH)
        )
    )
    if ids:
        db.execute(delete(RefResult).where(RefResult.id.in_(ids)))
        db.commit()
    return len(ids)


def _delete_runs(
    db: Session, logs: RunLogStore, condition: ColumnElement[bool], before: datetime
) -> int:
    """Finished runs past ``before`` that no kept ref result or current ref state needs."""
    rows = db.execute(
        select(Run.id, Run.log_path)
        .where(
            Run.status.in_(FINISHED),
            condition,
            Run.finished_at < before,
            ~exists().where(RefResult.run_id == Run.id),
            ~exists().where(RefState.last_run_id == Run.id),
        )
        .limit(BATCH)
    ).all()
    if not rows:
        return 0
    ids = [r.id for r in rows]
    db.execute(delete(RunTrigger).where(RunTrigger.run_id.in_(ids)))
    db.execute(delete(Run).where(Run.id.in_(ids)))
    db.commit()
    # Files go after their rows are gone: a crash in between leaves a stray file, never
    # a run that points to a missing log.
    for r in rows:
        _remove_log(logs, r.log_path)
    return len(rows)


def _drop_logs(db: Session, logs: RunLogStore, before: datetime) -> int:
    """Logs of runs with changes, past their own retention; the runs themselves stay."""
    rows = db.execute(
        select(Run.id, Run.log_path)
        .where(Run.has_changes.is_(True), Run.log_path.is_not(None), Run.finished_at < before)
        .limit(BATCH)
    ).all()
    if not rows:
        return 0
    db.execute(update(Run).where(Run.id.in_([r.id for r in rows])).values(log_path=None))
    db.commit()
    for r in rows:
        _remove_log(logs, r.log_path)
    return len(rows)


def _remove_log(logs: RunLogStore, relative: str | None) -> None:
    try:
        logs.delete(relative)
    except OSError:
        log.warning("could not delete run log %s", relative, exc_info=True)


def _delete_audit(db: Session, before: datetime) -> int:
    ids = list(db.scalars(select(AuditLog.id).where(AuditLog.created_at < before).limit(BATCH)))
    if ids:
        db.execute(delete(AuditLog).where(AuditLog.id.in_(ids)))
        db.commit()
    return len(ids)


def _delete_notifications(db: Session, before: datetime) -> int:
    ids = list(
        db.scalars(
            select(NotifyOutbox.id)
            .where(NotifyOutbox.status.in_(("sent", "dropped")), NotifyOutbox.created_at < before)
            .limit(BATCH)
        )
    )
    if ids:
        db.execute(delete(NotifyOutbox).where(NotifyOutbox.id.in_(ids)))
        db.commit()
    return len(ids)


def _delete_revisions(db: Session, before: datetime) -> int:
    """Old revisions that are no job's current one and that no remaining run used.

    They go with the audit log, which refers to them by number (REQ-AUD-05).
    """
    ids = list(
        db.scalars(
            select(JobConfigRevision.id)
            .where(
                ~exists().where(SyncJob.current_revision_id == JobConfigRevision.id),
                ~exists().where(Run.config_revision_id == JobConfigRevision.id),
                JobConfigRevision.created_at < before,
            )
            .limit(BATCH)
        )
    )
    if ids:
        db.execute(delete(JobConfigRevision).where(JobConfigRevision.id.in_(ids)))
        db.commit()
    return len(ids)
