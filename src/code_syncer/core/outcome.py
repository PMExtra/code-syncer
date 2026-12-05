"""Run outcome and retry decisions (design §8.4, §9.4)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from code_syncer.core.errors import ErrorCode, retry_limit
from code_syncer.core.plan import CHANGE_ACTIONS, ItemStatus, PlanItem


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELED = "canceled"


FINISHED = frozenset({RunStatus.SUCCEEDED, RunStatus.PARTIAL, RunStatus.FAILED, RunStatus.CANCELED})


def run_outcome(items: Sequence[PlanItem], run_error: ErrorCode | None) -> RunStatus:
    if run_error is ErrorCode.CANCELED:
        return RunStatus.CANCELED
    if run_error is not None:
        return RunStatus.FAILED
    failed = sum(1 for i in items if i.status is ItemStatus.FAILED)
    if failed == 0:
        return RunStatus.SUCCEEDED
    succeeded = sum(1 for i in items if i.status is ItemStatus.SUCCESS)
    return RunStatus.PARTIAL if succeeded else RunStatus.FAILED


def has_changes(items: Sequence[PlanItem]) -> bool:
    return any(i.status is ItemStatus.SUCCESS and i.action in CHANGE_ACTIONS for i in items)


@dataclass(frozen=True)
class RetryDecision:
    retry: bool
    scope: list[str] | None = None  # None means the whole job
    delay_seconds: float = 0.0


NO_RETRY = RetryDecision(retry=False)


def decide_retry(
    status: RunStatus,
    run_error: ErrorCode | None,
    items: Sequence[PlanItem],
    attempt: int,
    max_attempts: int = 3,
    base_delay: float = 10.0,
    scope: list[str] | None = None,
) -> RetryDecision:
    """``attempt`` is the number of automatic retries already made in this failure streak.

    ``scope`` is the scope of the run being judged. Failed refs are retried alone; a
    failure that belongs to a whole target (no source ref) repeats the run's own scope.
    How many retries a failure gets depends on its code (``retry_limit``).
    """
    if status not in (RunStatus.PARTIAL, RunStatus.FAILED):
        return NO_RETRY
    delay = base_delay * 2**attempt
    if run_error is not None:
        retry = attempt < retry_limit(run_error, max_attempts)
        return RetryDecision(True, None, delay) if retry else NO_RETRY
    refs = {
        i.source_ref
        for i in items
        if i.status is ItemStatus.FAILED and attempt < retry_limit(i.reason_code, max_attempts)
    }
    if not refs:
        return NO_RETRY
    if "" in refs:
        return RetryDecision(True, scope, delay)
    return RetryDecision(True, sorted(refs), delay)


def merge_scope(a: list[str] | None, b: list[str] | None) -> list[str] | None:
    """Union of two run scopes; a full-job scope (None) absorbs any ref scope."""
    if a is None or b is None:
        return None
    return sorted(set(a) | set(b))
