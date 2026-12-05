"""Refspec-style ref patterns (design §7.1)."""

from __future__ import annotations

from dataclasses import dataclass

_FORBIDDEN_CHARS = frozenset(" ~^:?*[\\\x7f")


def is_valid_ref_name(name: str) -> bool:
    """Mirror ``git check-ref-format`` for full ref names (without options)."""
    if not name.startswith("refs/") or name.endswith("/") or name.endswith("."):
        return False
    if "//" in name or ".." in name or "@{" in name or name == "@":
        return False
    if any(ch in _FORBIDDEN_CHARS or ord(ch) < 0x20 for ch in name):
        return False
    for component in name.split("/"):
        if not component or component.startswith(".") or component.endswith(".lock"):
            return False
    return True


class PatternError(ValueError):
    pass


@dataclass(frozen=True)
class RefPattern:
    """A full ref name with at most one ``*`` that matches any characters, ``/`` included."""

    text: str

    def __post_init__(self) -> None:
        if not self.text.startswith("refs/"):
            raise PatternError(f"pattern must start with refs/: {self.text!r}")
        if self.text.count("*") > 1:
            raise PatternError(f"pattern may contain at most one '*': {self.text!r}")
        probe = self.text.replace("*", "x")
        if not is_valid_ref_name(probe):
            raise PatternError(f"invalid ref pattern: {self.text!r}")

    @property
    def is_wildcard(self) -> bool:
        return "*" in self.text

    def match(self, ref: str) -> str | None:
        """Return the part matched by ``*`` ("" for a literal match), or None."""
        if not self.is_wildcard:
            return "" if ref == self.text else None
        prefix, suffix = self.text.split("*")
        if len(ref) < len(prefix) + len(suffix):
            return None
        if ref.startswith(prefix) and ref.endswith(suffix):
            return ref[len(prefix) : len(ref) - len(suffix)]
        return None

    def substitute(self, capture: str) -> str:
        return self.text.replace("*", capture) if self.is_wildcard else self.text
