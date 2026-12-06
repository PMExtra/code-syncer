"""Run outcome and retry decisions (design §8.4, §9.4)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from code_syncer.core.errors import RETRYABLE, ErrorCode, retry_limit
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
    # Nothing in the run could have been retried: the streak of retryable failures is
    # over and the job's retry count starts again from zero (design §9.4).
    streak_over: bool = False


NO_RETRY = RetryDecision(retry=False)
STREAK_OVER = RetryDecision(retry=False, streak_over=True)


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
        limit = retry_limit(run_error, max_attempts)
        if limit == 0:
            return STREAK_OVER
        return RetryDecision(True, None, delay) if attempt < limit else NO_RETRY
    limits: dict[str, int] = {}  # per source ref, the most retries any of its failures gets
    for i in items:
        if i.status is ItemStatus.FAILED:
            limit = retry_limit(i.reason_code, max_attempts)
            limits[i.source_ref] = max(limit, limits.get(i.source_ref, 0))
    if not any(limits.values()):
        return STREAK_OVER  # e.g. only refs rejected as non-fast-forward
    refs = {ref for ref, limit in limits.items() if attempt < limit}
    if not refs:
        return NO_RETRY  # retryable failures, but out of retries
    if "" in refs:
        return RetryDecision(True, scope, delay)
    return RetryDecision(True, sorted(refs), delay)


def source_settled(
    status: RunStatus, run_error: ErrorCode | None, items: Sequence[PlanItem]
) -> bool:
    """Whether a run left nothing of what it read from the source to try again.

    True when it succeeded, or when nothing that failed is known to pass on its own
    (e.g. refs rejected as non-fast-forward, or an error no pattern explains). A run
    with transient failures (``RETRYABLE``) has not settled: polling must still see
    the source as changed once the automatic retries are used up (design §9.5). The
    error codes alone decide, not how many retries are configured.

    A run that was canceled or aborted on a run-level error did not get through what
    it read (a worker reports no fingerprint for those anyway).
    """
    if status is RunStatus.SUCCEEDED:
        return True
    if status not in (RunStatus.PARTIAL, RunStatus.FAILED) or run_error is not None:
        return False
    return not any(i.status is ItemStatus.FAILED and i.reason_code in RETRYABLE for i in items)


def merge_scope(a: list[str] | None, b: list[str] | None) -> list[str] | None:
    """Union of two run scopes; a full-job scope (None) absorbs any ref scope."""
    if a is None or b is None:
        return None
    return sorted(set(a) | set(b))
