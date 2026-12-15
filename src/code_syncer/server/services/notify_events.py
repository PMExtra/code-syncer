"""Notification events from runs: de-duplication and fan-out (design §13.1, §13.2).

Events are written to the outbox in the transaction that produces them, so a run's
outcome and its notifications commit together. Sending happens later
(``notify_delivery``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import RunStatus
from code_syncer.core.plan import Action, ItemStatus, PlanItem
from code_syncer.server.models import (
    JobRemote,
    NotifyChannel,
    NotifyOutbox,
    NotifyState,
    NotifySubscription,
    Run,
    SyncJob,
    Team,
    utcnow,
)

if TYPE_CHECKING:
    from code_syncer.server.config import Settings

JOB = "job"
NEVER = datetime(1970, 1, 1, tzinfo=UTC)  # last_sent_at of a fault no channel heard of
MAX_LINES = 20  # refs listed in one notification; the rest are counted

TITLES = {
    "run_failed": "同步失败",
    "run_recovered": "同步已恢复",
    "ref_force_updated": "发生强制覆盖",
    "ref_deleted": "发生 ref 删除",
    "credential_invalid": "凭据失效",
    "credential_expiring": "凭据即将到期",
    "worker_offline": "Worker 离线",
    "worker_recovered": "Worker 恢复在线",
    "worker_incompatible": "Worker 版本不兼容",
    "no_available_worker": "长时间无可用 Worker",
}


def run_events(
    db: Session,
    run: Run,
    job: SyncJob,
    items: Sequence[PlanItem],
    status: RunStatus,
    error: ErrorCode | None,
    message: str,
    settings: Settings,
    *,
    retrying: bool,
) -> None:
    """The team events of a run that just ended (design §13.1)."""
    if run.dry_run:
        return
    now = utcnow()
    names = _remote_names(db, job.id)
    base = _base(db, run, job, settings, now)
    failing = status in (RunStatus.PARTIAL, RunStatus.FAILED)
    if status is RunStatus.SUCCEEDED or failing:
        failed = sorted(
            (
                i.source_ref,
                names.get(i.target_remote_id, i.target_remote_id),
                i.target_ref,
                str(i.reason_code or ""),
            )
            for i in items
            if i.status is ItemStatus.FAILED
        )
        fault = _Fault.of(_state(db, job.id, "run_failed"))
        if fault is None and (not failing or retrying):
            pass  # nothing was told: nothing to recover, or not yet to tell
        elif fault is not None and retrying:
            # The retry runs only the failed refs: what passed here is not checked
            # again, so it is noted now; judged when the retries are over (§13.1).
            fault.update(run.scope, failed, error)
            fault.save()
        elif fault is None:
            _new_fault(db, job.id, failed, error, now)
            if not _told_failure(db, job, base, failed, error, message, 0):
                unsent(db, JOB, job.id, "run_failed")
        else:
            fault.update(run.scope, failed, error)
            if not fault.outstanding_items and not fault.outstanding_errors:
                db.execute(
                    delete(NotifyState).where(
                        NotifyState.subject_type == JOB, NotifyState.subject_id == job.id
                    )
                )
                enqueue(
                    db,
                    job.team_id,
                    job.id,
                    "run_recovered",
                    {**base, "lines": ["作业已恢复正常同步。"]},
                )
            elif failing:
                held_back = fault.judge(now, timedelta(hours=settings.notifications.quiet_hours))
                fault.save()
                if held_back is not None and not _told_failure(
                    db, job, base, failed, error, message, held_back
                ):
                    unsent(db, JOB, job.id, "run_failed")
            else:
                fault.save()  # some refs passed; others are still outstanding
    for event, action in (
        ("ref_force_updated", Action.FORCE_UPDATE),
        ("ref_deleted", Action.DELETE),
    ):
        refs = [
            f"{names.get(i.target_remote_id, i.target_remote_id)}：{i.target_ref}"
            for i in items
            if i.status is ItemStatus.SUCCESS and i.action is action
        ]
        if refs:
            enqueue(db, job.team_id, job.id, event, {**base, "lines": _listed(sorted(refs))})


def _state(db: Session, job_id: str, event: str) -> NotifyState | None:
    return db.scalar(
        select(NotifyState).where(
            NotifyState.subject_type == JOB,
            NotifyState.subject_id == job_id,
            NotifyState.event == event,
        )
    )


Item = tuple[str, str, str, str]  # source ref, target remote, target ref, reason code


@dataclass
class _Fault:
    """A job's ``run_failed`` state: what was judged told (even if no channel heard it),
    what is still failing (§13.1, §13.2)."""

    state: NotifyState
    known_items: set[Item]
    known_errors: set[str]
    outstanding_items: set[Item]
    outstanding_errors: set[str]

    @classmethod
    def of(cls, state: NotifyState | None) -> _Fault | None:
        if state is None:
            return None
        d = state.detail or {}

        def items(key: str) -> set[Item]:
            return {(str(a), str(b), str(c), str(e)) for a, b, c, e in d.get(key) or []}

        return cls(
            state,
            items("known_items"),
            set(d.get("known_errors") or []),
            items("outstanding_items"),
            set(d.get("outstanding_errors") or []),
        )

    def update(self, scope: list[str] | None, failed: list[Item], error: ErrorCode | None) -> None:
        """Replace what this run checked with what it found."""
        if error is not None:  # the run checked no ref
            self.outstanding_items |= set(failed)
            self.outstanding_errors.add(str(error))
            return
        checked = None if scope is None else set(scope)
        # A target reachable again: its refs failed for the same reason go with it.
        still = {(f[1], f[3]) for f in failed if not f[0]}
        gone = {(f[1], f[3]) for f in self.outstanding_items if not f[0]} - still
        # Target-level failures (no source ref) are checked by any run that got through.
        self.outstanding_items = {
            f
            for f in self.outstanding_items
            if checked is not None and f[0] and f[0] not in checked and (f[1], f[3]) not in gone
        } | set(failed)
        self.outstanding_errors = set()

    def judge(self, now: datetime, quiet: timedelta) -> int | None:
        """How many were held back, if a failure is to be told now; else None."""
        state = self.state
        if not (
            self.outstanding_items <= self.known_items
            and self.outstanding_errors <= self.known_errors
        ):
            self.known_items |= self.outstanding_items  # a new fault: told at once
            self.known_errors |= self.outstanding_errors
            state.last_sent_at, state.suppressed_count = now, 0
            return 0
        if now - state.last_sent_at < quiet:
            state.suppressed_count += 1
            return None
        held_back = state.suppressed_count
        state.last_sent_at, state.suppressed_count = now, 0
        return held_back

    def save(self) -> None:
        self.state.fingerprint = _fingerprint(self.known_items, self.known_errors)
        self.state.detail = _detail(
            self.known_items, self.known_errors, self.outstanding_items, self.outstanding_errors
        )


def _fingerprint(items: set[Item], errors: set[str]) -> str:
    return hashlib.sha256(repr((sorted(errors), sorted(items))).encode()).hexdigest()


def _detail(
    known: set[Item], known_errors: set[str], items: set[Item], errors: set[str]
) -> dict[str, Any]:
    return {
        "known_items": sorted(known),
        "known_errors": sorted(known_errors),
        "outstanding_items": sorted(items),
        "outstanding_errors": sorted(errors),
    }


def _new_fault(
    db: Session, job_id: str, failed: list[Item], error: ErrorCode | None, now: datetime
) -> None:
    items, errors = set(failed), set() if error is None else {str(error)}
    db.add(
        NotifyState(
            subject_type=JOB,
            subject_id=job_id,
            event="run_failed",
            fingerprint=_fingerprint(items, errors),
            detail=_detail(items, errors, items, errors),
            last_sent_at=now,
            suppressed_count=0,
        )
    )


def _told_failure(
    db: Session,
    job: SyncJob,
    base: dict[str, Any],
    failed: list[Item],
    error: ErrorCode | None,
    message: str,
    held_back: int,
) -> int:
    lines = []
    if error is not None:
        lines.append(f"错误：{error}" + (f"（{message}）" if message else ""))
    lines += _listed([f"{remote}：{ref}（{code}）" for _, remote, ref, code in failed])
    if held_back:
        lines.append(f"上次通知后又发生 {held_back} 次相同的失败。")
    return enqueue(
        db, job.team_id, job.id, "run_failed", {**base, "lines": lines, "suppressed": held_back}
    )


def fault(
    db: Session,
    subject_type: str,
    subject_id: str,
    event: str,
    fingerprint: str,
    now: datetime,
    settings: Settings,
) -> int | None:
    """A fault of one fingerprint per subject (design §13.2): how many were held back
    since the last notice if this one is to go now, else None."""
    state = db.scalar(
        select(NotifyState).where(
            NotifyState.subject_type == subject_type,
            NotifyState.subject_id == subject_id,
            NotifyState.event == event,
        )
    )
    if state is None:
        db.add(
            NotifyState(
                subject_type=subject_type,
                subject_id=subject_id,
                event=event,
                fingerprint=fingerprint,
                last_sent_at=now,
                suppressed_count=0,
            )
        )
        return 0
    quiet = timedelta(hours=settings.notifications.quiet_hours)
    if state.fingerprint == fingerprint and now - state.last_sent_at < quiet:
        state.suppressed_count += 1
        return None
    held_back = state.suppressed_count if state.fingerprint == fingerprint else 0
    state.fingerprint, state.last_sent_at, state.suppressed_count = fingerprint, now, 0
    return held_back


def unsent(db: Session, subject_type: str, subject_id: str, event: str) -> None:
    """The notice a fault let through reached no channel (none subscribed or enabled):
    its quiet period does not start, so that a channel added meanwhile hears of the fault
    the next time it occurs (design §13.2)."""
    state = db.scalar(
        select(NotifyState).where(
            NotifyState.subject_type == subject_type,
            NotifyState.subject_id == subject_id,
            NotifyState.event == event,
        )
    )
    if state is not None:
        state.last_sent_at, state.suppressed_count = NEVER, 0


def enqueue(
    db: Session, team_id: str | None, job_id: str | None, event: str, payload: dict[str, Any]
) -> int:
    """One outbox row per enabled channel subscribed to the event.

    ``job_id`` None: an event of no job (e.g. of a credential), for team-wide
    subscriptions only; ``team_id`` None: a platform event, for platform channels
    (design §13.3).
    """
    matches: ColumnElement[bool] = NotifySubscription.job_id.is_(None)
    if job_id is not None:
        matches = or_(NotifySubscription.job_id.is_(None), NotifySubscription.job_id == job_id)
    rows = db.execute(
        select(NotifyChannel.id, NotifySubscription.events)
        .join(NotifySubscription, NotifySubscription.channel_id == NotifyChannel.id)
        .where(
            NotifyChannel.team_id.is_(None)
            if team_id is None
            else NotifyChannel.team_id == team_id,
            NotifyChannel.enabled.is_(True),
            NotifyChannel.deleted_at.is_(None),
            matches,
        )
    ).all()
    channels = sorted({r.id for r in rows if event in (r.events or [])})
    for channel_id in channels:
        db.add(
            NotifyOutbox(channel_id=channel_id, event=event, payload={**payload, "event": event})
        )
    return len(channels)


def _base(db: Session, run: Run, job: SyncJob, settings: Settings, now: datetime) -> dict[str, Any]:
    team = db.get(Team, job.team_id)
    slug = team.slug if team is not None else job.team_id
    link = None
    if settings.server_url is not None:
        link = f"{settings.server_url.origin}/t/{slug}/runs/{run.id}"
    return {
        "team": slug,
        "job_id": job.id,
        "job": job.name,
        "run_id": run.id,
        "occurred_at": now.isoformat(),
        "link": link,
    }


def title(payload: dict[str, Any]) -> str:
    subject = payload.get("job") or payload.get("credential") or payload.get("worker") or "平台"
    return f"{TITLES.get(payload['event'], payload['event'])}：{subject}"


def _remote_names(db: Session, job_id: str) -> dict[str, str]:
    return {
        r.id: r.name
        for r in db.execute(select(JobRemote.id, JobRemote.name).where(JobRemote.job_id == job_id))
    }


def _listed(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LINES:
        return lines
    return [*lines[:MAX_LINES], f"……另有 {len(lines) - MAX_LINES} 项"]
