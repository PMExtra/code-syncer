"""Worker operations: platform events and why runs wait (design §10.5).

``check`` runs from the background loop once a minute: workers that went quiet or came
back, and runs no online worker can take. ``incompatible`` is called when a known
worker is refused for its protocol version. ``queue_reasons`` explains queued runs to
the people waiting for them (REQ-EXE-04).
"""

from __future__ import annotations

import hashlib
from collections import Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from code_syncer.core.outcome import RunStatus
from code_syncer.server.models import NotifyState, Run, SyncJob, Team, Worker, Zone, utcnow
from code_syncer.server.schemas import QueueReason
from code_syncer.server.services.notify_events import enqueue, fault, unsent
from code_syncer.server.services.runs import ONLINE_WINDOW, ClaimContext

if TYPE_CHECKING:
    from code_syncer.server.config import Settings

WORKER = "worker"
PLATFORM = "platform"
OFFLINE = "worker_offline"
RECOVERED = "worker_recovered"
INCOMPATIBLE = "worker_incompatible"
NO_WORKER = "no_available_worker"
OFFLINE_AFTER = timedelta(minutes=5)
STARVED_AFTER = timedelta(minutes=10)
STARVED_LIMIT = 1000  # waiting runs looked at per check


def incompatible(db: Session, worker: Worker, version: int, settings: Settings) -> None:
    """A known worker was refused for its protocol version (REQ-NFR-06)."""
    now = utcnow()
    held_back = fault(
        db, WORKER, worker.id, INCOMPATIBLE, _digest(f"protocol:{version}"), now, settings
    )
    _note_refusal(db, worker.id, now)
    if held_back is None:
        return
    shown = str(version) if len(str(version)) <= 10 else str(version)[:10] + "…"
    lines = [f"Worker 使用的协议版本 {shown} 已不受支持，请求被拒绝（426）。"]
    if worker.version:
        lines.append(f"Worker 版本：{worker.version}")
    lines.append("请将该 Worker 升级到与 Server 匹配的版本。")
    if held_back:
        lines.append(f"上次通知后又发生 {held_back} 次。")
    _tell(worker, INCOMPATIBLE, lines, now, settings, db)


def check(db: Session, settings: Settings, now: datetime | None = None) -> int:
    """Workers gone quiet or back, and runs no worker can take; how many were told."""
    now = now or utcnow()
    told = _workers(db, settings, now) + _starved(db, settings, now)
    db.commit()
    return told


def _workers(db: Session, settings: Settings, now: datetime) -> int:
    told = 0
    watched = list(
        db.scalars(
            select(Worker).where(
                Worker.deleted_at.is_(None),
                Worker.status.in_(("active", "paused")),
                Worker.builtin.is_(False),
                Worker.last_seen_at.is_not(None),
            )
        )
    )
    offline_states = {
        s.subject_id: s
        for s in db.scalars(
            select(NotifyState).where(
                NotifyState.subject_type == WORKER, NotifyState.event == OFFLINE
            )
        )
    }
    refused = _settle_incompatible(db)
    for worker in watched:
        assert worker.last_seen_at is not None  # noqa: S101 - selected so
        quiet = now - worker.last_seen_at
        if quiet >= OFFLINE_AFTER and worker.id in refused:
            continue  # refused, not gone: worker_incompatible says so already
        if quiet >= OFFLINE_AFTER:
            if fault(db, WORKER, worker.id, OFFLINE, "offline", now, settings) is not None:
                minutes = int(quiet.total_seconds() // 60)
                lines = [f"Worker 已 {minutes} 分钟没有联系 Server。", _zones_line(db, worker)]
                told += _tell(worker, OFFLINE, lines, now, settings, db) > 0
        elif worker.id in offline_states:
            db.delete(offline_states[worker.id])
            lines = ["Worker 已恢复与 Server 的联系。", _zones_line(db, worker)]
            told += _tell(worker, RECOVERED, lines, now, settings, db) > 0
    # Disabled or deleted workers are no longer watched: their state goes untold.
    watched_ids = {w.id for w in watched}
    gone = [i for i in offline_states if i not in watched_ids]
    if gone:
        db.execute(
            delete(NotifyState).where(
                NotifyState.subject_type == WORKER,
                NotifyState.event == OFFLINE,
                NotifyState.subject_id.in_(gone),
            )
        )
    return told


def _settle_incompatible(db: Session) -> set[str]:
    """Clear what no longer holds; the workers still refused.

    A worker served since it was last refused (a supported version), disabled or deleted
    has its state cleared untold. A refused worker may never have been served at all.
    """
    states = list(
        db.scalars(
            select(NotifyState).where(
                NotifyState.subject_type == WORKER, NotifyState.event == INCOMPATIBLE
            )
        )
    )
    if not states:
        return set()
    workers = {
        w.id: w
        for w in db.scalars(
            select(Worker).where(
                Worker.id.in_([s.subject_id for s in states]),
                Worker.deleted_at.is_(None),
                Worker.status != "disabled",
            )
        )
    }
    refused: set[str] = set()
    for state in states:
        worker = workers.get(state.subject_id)
        served = (
            worker is not None
            and worker.last_seen_at is not None
            and worker.last_seen_at > _refused_at(state)
        )
        if worker is None or served:
            db.delete(state)
        else:
            refused.add(state.subject_id)
    return refused


def _note_refusal(db: Session, worker_id: str, now: datetime) -> None:
    """When the worker was last refused: served after that, it has been upgraded. Not
    ``last_sent_at``, which tells nothing when no channel heard the notice (§13.2)."""
    state = db.scalar(
        select(NotifyState).where(
            NotifyState.subject_type == WORKER,
            NotifyState.subject_id == worker_id,
            NotifyState.event == INCOMPATIBLE,
        )
    )
    if state is not None:
        state.detail = {"refused_at": now.isoformat()}


def _refused_at(state: NotifyState) -> datetime:
    refused = (state.detail or {}).get("refused_at")
    return datetime.fromisoformat(refused) if refused else state.last_sent_at


def _starved(db: Session, settings: Settings, now: datetime) -> int:
    """Runs waiting long with no online worker for their zones: one platform event."""
    waiting_since = func.coalesce(Run.not_before, Run.created_at)
    rows = db.execute(
        select(Run.id, Run.job_id)
        .join(SyncJob, SyncJob.id == Run.job_id)
        .join(Team, Team.id == Run.team_id)
        .where(
            Run.status == RunStatus.QUEUED,
            waiting_since <= now - STARVED_AFTER,
            SyncJob.deleted_at.is_(None),
            SyncJob.enabled.is_(True),
            Team.deleted_at.is_(None),
        )
        .order_by(Run.created_at)
        .limit(STARVED_LIMIT)
    ).all()
    starved: Counter[frozenset[str]] = Counter()  # zones needed together -> runs
    if rows:
        zones = job_zones(db, {r.job_id for r in rows})
        workers = online_workers(db, now, active_only=True)
        for row in rows:
            need = zones.get(row.job_id)
            if need is not None and not any(_covers(w, need) for w in workers):
                starved[frozenset(need)] += 1
    if not starved:
        db.execute(
            delete(NotifyState).where(
                NotifyState.subject_type == PLATFORM, NotifyState.event == NO_WORKER
            )
        )
        return 0
    needed = sorted(sorted(z) for z in starved)
    fingerprint = _digest(";".join(",".join(z) for z in needed))
    if fault(db, PLATFORM, "queue", NO_WORKER, fingerprint, now, settings) is None:
        return 0
    ids = set().union(*starved)
    names = {i: n for i, n in db.execute(select(Zone.id, Zone.name).where(Zone.id.in_(ids)))}
    lines = ["以下网络区域组合没有在线的 Worker 可以执行，相关运行已排队超过 10 分钟："]
    for z in needed:
        label = "、".join(names.get(i, i) for i in z) or "（无区域）"
        lines.append(f"{label}：{starved[frozenset(z)]} 个运行")
    payload = _payload(None, now, settings, lines)
    if enqueue(db, None, None, NO_WORKER, payload):
        return 1
    unsent(db, PLATFORM, "queue", NO_WORKER)  # no quiet period for an unheard notice
    return 0


# ---- queue reasons (REQ-EXE-04) --------------------------------------------------


def queue_reasons(
    db: Session, runs: list[Run], now: datetime | None = None
) -> dict[str, QueueReason]:
    """Why each queued run waits: scheduled, job_busy, no_worker or waiting (§10.5)."""
    queued = [r for r in runs if r.status == RunStatus.QUEUED]
    if not queued:
        return {}
    now = now or utcnow()
    job_ids = {r.job_id for r in queued}
    busy = set(
        db.scalars(
            select(Run.job_id).where(Run.job_id.in_(job_ids), Run.status == RunStatus.RUNNING)
        )
    )
    zones = job_zones(db, job_ids)
    workers = online_workers(db, now, active_only=True)
    reasons: dict[str, QueueReason] = {}
    for run in queued:
        if run.not_before is not None and run.not_before > now:
            reasons[run.id] = "scheduled"
        elif run.job_id in busy:
            reasons[run.id] = "job_busy"
        elif not any(_covers(w, zones.get(run.job_id, set())) for w in workers):
            reasons[run.id] = "no_worker"
        else:
            reasons[run.id] = "waiting"
    return reasons


# ---- helpers -----------------------------------------------------------------------


def _digest(text: str) -> str:
    """Fault fingerprints are at most 64 characters (``NotifyState.fingerprint``)."""
    return hashlib.sha256(text.encode()).hexdigest()


def online_workers(db: Session, now: datetime, *, active_only: bool = False) -> list[Worker]:
    statuses = ("active",) if active_only else ("active", "paused")
    return list(
        db.scalars(
            select(Worker).where(
                Worker.deleted_at.is_(None),
                Worker.status.in_(statuses),
                Worker.last_seen_at >= now - ONLINE_WINDOW,
            )
        )
    )


def job_zones(db: Session, job_ids: set[str]) -> dict[str, set[str]]:
    """The zones of each job's enabled remotes, by its current revision."""
    context = ClaimContext.load(db, job_ids)
    out: dict[str, set[str]] = {}
    for job_id in job_ids:
        try:
            resolved = context.resolve(job_id)
        except KeyError, TypeError:
            continue
        if resolved is not None:
            out[job_id] = {s.zone_id for s in resolved[2].values()}
    return out


def _covers(worker: Worker, zones: set[str]) -> bool:
    return worker.all_zones or zones <= set(worker.zones or [])


def _zones_line(db: Session, worker: Worker) -> str:
    if worker.all_zones:
        return "覆盖区域：全部"
    names = db.scalars(select(Zone.name).where(Zone.id.in_(worker.zones or [])))
    return "覆盖区域：" + ("、".join(sorted(names)) or "无")


def _payload(
    worker: Worker | None, now: datetime, settings: Settings, lines: list[str]
) -> dict[str, Any]:
    link = None
    if settings.server_url is not None:
        link = f"{settings.server_url.origin}/admin/{'workers' if worker else 'runs'}"
    payload: dict[str, Any] = {"occurred_at": now.isoformat(), "lines": lines, "link": link}
    if worker is not None:
        payload |= {"worker_id": worker.id, "worker": worker.name}
    return payload


def _tell(
    worker: Worker, event: str, lines: list[str], now: datetime, settings: Settings, db: Session
) -> int:
    queued = enqueue(db, None, None, event, _payload(worker, now, settings, lines))
    if not queued and event != RECOVERED:  # a recovery leaves no state behind
        unsent(db, WORKER, worker.id, event)  # no quiet period for an unheard notice
    return queued
