"""Sync rules: mapping rules and mirror presets (design §7, ADR-0005)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from code_syncer.core.refs import PatternError, RefPattern

DEFAULT_MIRROR_NAMESPACES: tuple[str, ...] = ("refs/heads/", "refs/tags/")


class NonFastForward(StrEnum):
    REJECT = "reject"
    FORCE = "force"
    SKIP = "skip"


@dataclass(frozen=True)
class Rule:
    key: str
    source: RefPattern
    target: RefPattern
    excludes: tuple[RefPattern, ...] = ()
    non_ff: NonFastForward = NonFastForward.REJECT
    prune: bool = False
    # Target remote ids this rule applies to; None means every target.
    targets: frozenset[str] | None = None

    def applies_to(self, remote_id: str) -> bool:
        return self.targets is None or remote_id in self.targets

    def is_excluded(self, source_ref: str) -> bool:
        return any(p.match(source_ref) is not None for p in self.excludes)

    def map_source(self, source_ref: str) -> str | None:
        """Target ref produced from ``source_ref``, or None if not matched or excluded."""
        capture = self.source.match(source_ref)
        if capture is None or self.is_excluded(source_ref):
            return None
        return self.target.substitute(capture)

    def reverse(self, target_ref: str) -> str | None:
        """Source ref name that would map to ``target_ref`` (ignoring excludes)."""
        capture = self.target.match(target_ref)
        return None if capture is None else self.source.substitute(capture)


def make_rule(
    key: str,
    source_pattern: str,
    target_pattern: str | None = None,
    excludes: Iterable[str] = (),
    non_ff: NonFastForward | str = NonFastForward.REJECT,
    prune: bool = False,
    targets: Iterable[str] | None = None,
) -> Rule:
    source = RefPattern(source_pattern)
    target = RefPattern(target_pattern if target_pattern else source_pattern)
    if source.is_wildcard != target.is_wildcard:
        raise PatternError("source and target patterns must both contain '*' or neither")
    return Rule(
        key=key,
        source=source,
        target=target,
        excludes=tuple(RefPattern(e) for e in excludes),
        non_ff=NonFastForward(non_ff),
        prune=prune,
        targets=None if targets is None else frozenset(targets),
    )


def mirror_rules(namespaces: Sequence[str] = DEFAULT_MIRROR_NAMESPACES) -> list[Rule]:
    """Mirror mode is a preset: one force + prune rule per namespace (design §7.4)."""
    rules = []
    for ns in namespaces:
        segments = ns.split("/")[:-1]  # "refs/heads/" -> ["refs", "heads"]
        if (
            not ns.endswith("/")
            or len(segments) < 2
            or segments[0] != "refs"
            or "" in segments
            or "*" in ns
        ):
            # Not "refs/" itself: that would take in read-only refs such as GitLab's
            # refs/merge-requests/*, which mirror mode leaves alone (design §7.4).
            raise PatternError(
                f"mirror namespace must look like 'refs/<name>/' without '*': {ns!r}"
            )
    for i, a in enumerate(namespaces):
        for b in namespaces[i + 1 :]:
            if a.startswith(b) or b.startswith(a):
                raise PatternError(f"mirror namespaces overlap: {a!r} and {b!r}")
    for ns in namespaces:
        rules.append(
            make_rule(f"mirror:{ns}", f"{ns}*", f"{ns}*", non_ff=NonFastForward.FORCE, prune=True)
        )
    return rules


def literal_collisions(rules: Sequence[Rule]) -> list[tuple[Rule, Rule]]:
    """Static check: two literal rules writing one target ref from different sources."""
    found = []
    literal = [r for r in rules if not r.source.is_wildcard]
    for i, a in enumerate(literal):
        for b in literal[i + 1 :]:
            if a.target.text != b.target.text or a.source.text == b.source.text:
                continue
            if a.targets is None or b.targets is None or a.targets & b.targets:
                found.append((a, b))
    return found
