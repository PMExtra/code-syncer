"""Sync plan computation (design §8.2 – §8.3)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from code_syncer.core.errors import ErrorCode
from code_syncer.core.refs import is_valid_ref_name
from code_syncer.core.rules import NonFastForward, Rule


class Action(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    FORCE_UPDATE = "force_update"
    DELETE = "delete"
    NOOP = "noop"
    SKIP = "skip"


class ItemStatus(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    PLANNED = "planned"


CHANGE_ACTIONS = frozenset({Action.CREATE, Action.UPDATE, Action.FORCE_UPDATE, Action.DELETE})


@dataclass
class PlanItem:
    target_remote_id: str
    rule_key: str
    source_ref: str
    source_sha: str | None
    target_ref: str
    old_sha: str | None
    new_sha: str | None
    action: Action
    non_ff: NonFastForward = NonFastForward.REJECT
    status: ItemStatus = ItemStatus.PENDING
    reason_code: ErrorCode | None = None
    message: str = ""

    def fail(self, code: ErrorCode, message: str = "") -> None:
        self.status = ItemStatus.FAILED
        self.reason_code = code
        self.message = message

    @property
    def needs_push(self) -> bool:
        return self.status is ItemStatus.PENDING and self.action in CHANGE_ACTIONS


@dataclass
class _Production:
    sources: list[tuple[str, Rule]] = field(default_factory=list)


def in_scope(source_ref: str, scope: Collection[str] | None) -> bool:
    return scope is None or source_ref in scope


def source_candidates(
    rules: Sequence[Rule], source_refs: Collection[str], scope: Collection[str] | None
) -> list[str]:
    """Source refs that some rule maps and that fall in the run scope: what to fetch."""
    return sorted(
        ref
        for ref in source_refs
        if in_scope(ref, scope) and any(r.map_source(ref) is not None for r in rules)
    )


def compute_plan(
    rules: Sequence[Rule],
    source_refs: Mapping[str, str],
    target_refs: Mapping[str, Mapping[str, str]],
    scope: Collection[str] | None = None,
) -> list[PlanItem]:
    """Compute per-(target remote, target ref) items.

    ``source_refs`` must be the full source ref list even for a scoped run, so that
    prune never deletes a ref another rule would produce from an out-of-scope source.
    """
    produced: dict[str, dict[str, _Production]] = {remote: {} for remote in target_refs}
    for rule in rules:
        for src in sorted(source_refs):
            target_ref = rule.map_source(src)
            if target_ref is None:
                continue
            for remote in target_refs:
                if rule.applies_to(remote):
                    prod = produced[remote].setdefault(target_ref, _Production())
                    if all(s != src for s, _ in prod.sources):
                        prod.sources.append((src, rule))

    items: list[PlanItem] = []
    for remote, mapping in produced.items():
        current = target_refs[remote]
        for target_ref, prod in mapping.items():
            if not any(in_scope(s, scope) for s, _ in prod.sources):
                continue
            old = current.get(target_ref)
            if len(prod.sources) > 1:
                names = ", ".join(s for s, _ in prod.sources)
                for src, rule in prod.sources:
                    item = _upsert(remote, rule, src, source_refs[src], target_ref, old)
                    item.fail(ErrorCode.REF_COLLISION, f"multiple sources map here: {names}")
                    items.append(item)
                continue
            src, rule = prod.sources[0]
            item = _upsert(remote, rule, src, source_refs[src], target_ref, old)
            if not is_valid_ref_name(target_ref):
                item.fail(ErrorCode.INVALID_REF_NAME, f"invalid target ref name: {target_ref}")
            items.append(item)

    deleted: set[tuple[str, str]] = set()
    for rule in rules:
        if not rule.prune:
            continue
        for remote, current in target_refs.items():
            if not rule.applies_to(remote):
                continue
            for target_ref in sorted(current):
                origin = rule.reverse(target_ref)
                if (
                    origin is None
                    or target_ref in produced[remote]
                    or (remote, target_ref) in deleted
                ):
                    continue
                if rule.is_excluded(origin) or not in_scope(origin, scope):
                    continue
                deleted.add((remote, target_ref))
                items.append(
                    PlanItem(
                        target_remote_id=remote,
                        rule_key=rule.key,
                        source_ref=origin,
                        source_sha=None,
                        target_ref=target_ref,
                        old_sha=current[target_ref],
                        new_sha=None,
                        action=Action.DELETE,
                        non_ff=rule.non_ff,
                    )
                )
    return items


def _upsert(
    remote: str, rule: Rule, src: str, sha: str, target_ref: str, old: str | None
) -> PlanItem:
    if old is None:
        action = Action.CREATE
    elif old == sha:
        action = Action.NOOP
    else:
        action = Action.UPDATE
    item = PlanItem(
        target_remote_id=remote,
        rule_key=rule.key,
        source_ref=src,
        source_sha=sha,
        target_ref=target_ref,
        old_sha=old,
        new_sha=sha,
        action=action,
        non_ff=rule.non_ff,
    )
    if action is Action.NOOP:
        item.status = ItemStatus.SUCCESS
    return item


def apply_fast_forward(item: PlanItem, is_fast_forward: bool) -> None:
    """Apply the rule's non-fast-forward policy to an UPDATE item (design §8.3)."""
    if item.action is not Action.UPDATE or item.status is not ItemStatus.PENDING:
        return
    if item.target_ref.startswith("refs/tags/"):
        is_fast_forward = False
    if is_fast_forward:
        return
    if item.non_ff is NonFastForward.FORCE:
        item.action = Action.FORCE_UPDATE
    elif item.non_ff is NonFastForward.SKIP:
        item.action = Action.SKIP
        item.status = ItemStatus.SKIPPED
        item.message = "non-fast-forward skipped by rule"
    else:
        item.fail(ErrorCode.NON_FAST_FORWARD, "target cannot be fast-forwarded")
