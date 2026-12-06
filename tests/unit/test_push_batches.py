"""Push batches stay within the command-line limits of every platform (design §16)."""

from __future__ import annotations

from code_syncer.core.plan import Action, PlanItem
from code_syncer.worker.executor import _lease_arg, _refspec_arg, push_batches

SHA = "a" * 40


def _item(ref: str) -> PlanItem:
    return PlanItem("t", "r", ref, SHA, ref, SHA, "b" * 40, Action.UPDATE)


def _length(batch: list[PlanItem]) -> int:
    return sum(len(_lease_arg(i)) + len(_refspec_arg(i)) + 6 for i in batch)


def test_batches_are_bounded_by_count() -> None:
    items = [_item(f"refs/heads/b{i}") for i in range(5)]
    assert [len(b) for b in push_batches(items, 2, 10**6)] == [2, 2, 1]


def test_long_ref_names_are_bounded_by_length() -> None:
    """500 refs of 200-character names would break a Windows command line (32767)."""
    items = [_item("refs/heads/" + "x" * 190 + f"{i:04d}") for i in range(500)]
    batches = push_batches(items, 500, 24_000)
    assert len(batches) > 1
    assert all(_length(b) <= 24_000 for b in batches)
    assert [i for b in batches for i in b] == items  # nothing lost, order kept


def test_a_single_oversized_ref_gets_its_own_batch() -> None:
    items = [_item("refs/heads/short"), _item("refs/heads/" + "x" * 500)]
    assert [len(b) for b in push_batches(items, 500, 100)] == [1, 1]


def test_deletes_count_their_own_arguments() -> None:
    gone = PlanItem("t", "r", "refs/heads/x", None, "refs/heads/x", SHA, None, Action.DELETE)
    assert _refspec_arg(gone) == ":refs/heads/x"
    assert _lease_arg(gone) == f"--force-with-lease=refs/heads/x:{SHA}"
