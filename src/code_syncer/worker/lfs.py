"""Git LFS objects for the refs a run pushes (design §8.5, ADR-0023)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from code_syncer.core.redact import redact
from code_syncer.worker.git import COMMAND_BUDGET, GitSession, arg_batches

# The refs the cache keeps (the executor's namespaces are below it).
NS = "refs/code-syncer/"
# git-lfs never treats a blob this large as a pointer (BlobSizeCutoff).
POINTER_MAX = 1024
# The version values git-lfs accepts (lfs/pointer.go, v1Aliases).
POINTER_VERSIONS = frozenset(
    {
        "http://git-media.io/v/2",
        "https://hawser.github.com/spec/v1",
        "https://git-lfs.github.com/spec/v1",
    }
)
_MARKER = re.compile(rb"git-media|hawser|git-lfs")
# Go's extRE is a prefix match with ASCII \w: what follows the first name character is free.
_EXT_KEY = re.compile(r"ext-[0-9]-[0-9A-Za-z_]")
_OID = re.compile(r"sha256:([0-9a-f]{64})")
_SIZE = re.compile(r"[+-]?[0-9]+")
_KEYS = ("version", "oid", "size")
# What Go's bytes.TrimSpace removes (unicode.IsSpace); str.strip() would also remove
# U+001C..U+001F.
_GO_SPACE = (
    "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
READ_CHUNK = 2000  # small blobs read per cat-file process: bounded memory
_LFS_OBJECT_ERROR = re.compile(r"^\[([0-9a-f]{64})\] ", re.MULTILINE)


@dataclass(frozen=True, order=True)
class LfsObject:
    oid: str
    size: int


def parse_pointer(data: bytes) -> LfsObject | None:
    """The object an LFS pointer names, decided as git-lfs decides it (lfs/pointer.go):
    surrounding whitespace and blank lines ignored, ``version``, ``oid`` and ``size`` in
    that order, ``ext-N-name`` lines anywhere before ``size``."""
    if len(data) >= POINTER_MAX or _MARKER.search(data) is None:
        return None
    # Bytes that are not UTF-8 stay as they are (surrogate escapes), as in Go strings.
    text = data.decode("utf-8", "surrogateescape").strip(_GO_SPACE)
    if not text:
        return None
    core: dict[str, str] = {}
    extensions: dict[str, str] = {}  # the last value of each extension key counts
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        if not line:
            continue
        key, sep, value = line.partition(" ")
        if not sep or len(core) == len(_KEYS):
            return None
        if key != _KEYS[len(core)]:
            if _EXT_KEY.match(key) is None:
                return None
            extensions[key] = value
            continue
        core[key] = value
    if any(_OID.fullmatch(value) is None for value in extensions.values()):
        return None
    priorities = [key[4] for key in extensions]
    if len(set(priorities)) != len(priorities):
        return None
    oid = _OID.fullmatch(core.get("oid", ""))
    size = core.get("size", "")
    if core.get("version") not in POINTER_VERSIONS or oid is None or not _SIZE.fullmatch(size):
        return None
    if not 0 <= int(size) < 2**63:
        return None
    return LfsObject(oid.group(1), int(size))


def failed_objects(stderr: str) -> set[str]:
    """Object ids git-lfs reports per object (``[oid] message``) when a transfer fails."""
    return set(_LFS_OBJECT_ERROR.findall(stderr))


def _spec(new: Iterable[str], exclude: Iterable[str]) -> str:
    return "".join(f"{sha}\n" for sha in new) + "".join(f"^{sha}\n" for sha in exclude)


class LfsScanner:
    """Finds the LFS objects that commits introduce relative to what a target has."""

    def __init__(self, git: GitSession, repo: Path) -> None:
        self.git = git
        self.repo = repo

    def present(self, shas: Iterable[str]) -> list[str]:
        """The given objects that the cache holds, in their given order."""
        wanted = list(dict.fromkeys(shas))
        if not wanted:
            return []
        listing = self.git.run(
            ["cat-file", "--batch-check=%(objectname)"],
            cwd=self.repo,
            stdin="".join(f"{sha}\n" for sha in wanted),
        ).stdout.split("\n")
        return [sha for sha, line in zip(wanted, listing, strict=False) if line == sha]

    def pointers(self, new: Iterable[str], exclude: Iterable[str]) -> dict[str, LfsObject]:
        """Pointer blobs reachable from ``new`` but not from ``exclude``: blob sha -> object.

        One history walk that lists only blobs small enough to be pointers; those are
        read in chunks, so memory does not grow with the size of the history.
        """
        listed = self.git.run(
            [
                "rev-list",
                "--objects",
                "--no-object-names",
                f"--filter=combine:object:type=blob+blob:limit={POINTER_MAX}",
                "--filter-provided-objects",  # the tips themselves too
                "--stdin",
            ],
            cwd=self.repo,
            stdin=_spec(new, exclude),
        ).stdout.split()
        found: dict[str, LfsObject] = {}
        for start in range(0, len(listed), READ_CHUNK):
            chunk = listed[start : start + READ_CHUNK]
            raw = self.git.run(
                ["cat-file", "--batch=%(objectname) %(objectsize)"],
                cwd=self.repo,
                stdin="".join(f"{sha}\n" for sha in chunk),
                raw=True,
            ).raw_stdout
            pos = 0
            for _ in chunk:
                end = raw.index(b"\n", pos)
                sha, _, size = raw[pos:end].decode().partition(" ")
                start_of = end + 1
                pointer = parse_pointer(raw[start_of : start_of + int(size)])
                pos = start_of + int(size) + 1  # the content is followed by a newline
                # git-lfs has every empty object without storing or moving it: there
                # is nothing to download or upload for a pointer of size 0.
                if pointer is not None and pointer.size:
                    found[sha] = pointer
        return found

    def introducers(self, blobs: set[str], new: list[str], exclude: list[str]) -> set[str]:
        """Which of ``new`` bring any of ``blobs`` into the target's history.

        Instead of a walk per ref: one walk over all of them finds the commits that add
        the blobs, then ``for-each-ref --contains`` (in batches under the command line
        limit) finds the tips that reach them.
        """
        if not blobs or not new:
            return set()
        listing = self.git.root / "introducers.log"
        self.git.run(
            [
                "log",
                "--format=%x00%H",
                "--raw",
                "--no-abbrev",
                "--no-renames",
                "-m",
                "--root",
                "--stdin",
            ],
            cwd=self.repo,
            stdin=_spec(new, exclude),
            stdout_to=listing,  # a whole history's diffs: read it as a stream
        )
        commits: set[str] = set()
        commit = ""
        try:
            with listing.open("rb") as lines:
                for raw_line in lines:
                    if raw_line.startswith(b"\0"):
                        commit = raw_line[1:].strip().decode()
                    elif raw_line.startswith(b":"):
                        fields = raw_line.split(b"\t", 1)[0].split(b" ")
                        if len(fields) > 3 and fields[3].decode() in blobs:
                            commits.add(commit)
        finally:
            listing.unlink(missing_ok=True)
        hit: set[str] = set()
        if commits:
            base = ["for-each-ref", "--format=%(objectname)"]
            args = [f"--contains={c}" for c in sorted(commits)]
            fixed = sum(len(a) + 3 for a in self.git.command([*base, NS], cwd=self.repo))
            for batch in arg_batches(args, max(COMMAND_BUDGET - fixed, 1)):
                out = self.git.run([*base, *batch, NS], cwd=self.repo).stdout
                hit.update(out.split())
        # A tip that is not a commit (a tag of a tree or blob) has no commits to contain.
        tips = self.git.run(
            ["cat-file", "--batch-check=%(objecttype)"],
            cwd=self.repo,
            stdin="".join(f"{sha}^{{commit}}\n" for sha in new),
        ).stdout.split("\n")
        for sha, kind in zip(new, tips, strict=False):
            if kind != "commit" and blobs & set(self.pointers([sha], exclude)):
                hit.add(sha)
        return hit & set(new)

    def cached(self, obj: LfsObject) -> bool:
        path = self.repo / "lfs" / "objects" / obj.oid[:2] / obj.oid[2:4] / obj.oid
        try:
            return path.stat().st_size == obj.size
        except OSError:
            return False

    def error_text(self, stderr: str) -> str:
        return redact(stderr.strip(), self.git.secrets)[-500:]
