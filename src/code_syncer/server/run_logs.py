"""Run logs stored as gzip files under the data dir (design §14.3).

A log is capped while it is written: the first half of the cap goes straight into the
gzip file; later text goes to a plain "tail" file next to it, which keeps only its last
half of the cap. Once the run's end is committed, ``finish`` appends the tail, after a
marker that says how much was cut out. Cuts fall on line breaks where one is near.

One log is read and written by one caller at a time: a read would otherwise fail as
``finish`` removes the tail, and Windows refuses to rename or delete an open file. The
Server is a single process, so a lock per log file is enough, shared by every store
object (the API, the end of a run and retention each make their own); on Windows,
renames and deletes are retried while another process (an antivirus scan, say) holds
the file.
"""

from __future__ import annotations

import contextlib
import functools
import gzip
import logging
import os
import sys
import threading
import time
import weakref
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
# How far a cut may move to land on a line break instead of mid-line.
LINE_SEARCH = 4096
CHUNK = 1024 * 1024
# Windows: how long a rename or delete waits out another process holding the file.
RETRY_ATTEMPTS = 20
RETRY_SECONDS = 0.1
WINDOWS = sys.platform == "win32"


_guard = threading.Lock()
# One lock per log file in this process, kept only while someone uses it.
_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()


def _lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def _merged(path: Path) -> Path:
    """Present while a tail already merged into the log could not be removed yet."""
    return path.with_name(path.name + ".merged")


def _retrying(operation: Callable[[], None]) -> None:
    """Run a rename or delete; on Windows, retry while the file is held open."""
    for attempt in range(RETRY_ATTEMPTS):
        try:
            operation()
            return
        except PermissionError:
            if not WINDOWS or attempt == RETRY_ATTEMPTS - 1:
                raise
            time.sleep(RETRY_SECONDS)


def truncation_marker(dropped: int) -> bytes:
    return f"\n[... {dropped} bytes truncated ...]\n".encode()


def _head_cut(data: bytes, room: int, follows_text: bool) -> int:
    """Bytes of ``data`` that fit in ``room``, ending after a line break if one is near.

    When ``data`` follows earlier text, its very start is also a place to cut: chunks
    of a log usually end with a line break.
    """
    newline = data.rfind(b"\n", max(0, room - LINE_SEARCH), room)
    if newline >= 0:
        return newline + 1
    if follows_text and room <= LINE_SEARCH:
        return 0
    cut = room
    while 0 < cut < len(data) and data[cut] & 0xC0 == 0x80:
        cut -= 1  # do not split a UTF-8 sequence
    return cut


def _tail_start(data: bytes, keep: int) -> int:
    """Where the last ``keep`` bytes of ``data`` start, moved to after a line break if near."""
    start = len(data) - keep
    newline = data.find(b"\n", start, start + LINE_SEARCH)
    if newline >= 0:
        return newline + 1
    while start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1
    return start


class RunLogStore:
    def __init__(self, root: Path, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self.root = root
        self.half = max(1, max_bytes // 2)

    def _lock(self, relative: str) -> threading.Lock:
        return _lock_for(self.root / relative)

    def relative_path(self, run_id: str, created_at: datetime) -> str:
        return f"{created_at:%Y}/{created_at:%m}/{run_id}.log.gz"

    def _paths(self, relative: str) -> tuple[Path, Path]:
        path = self.root / relative
        return path, path.with_name(path.name + ".tail")

    def append(self, relative: str, text: str, received: int = 0) -> int:
        """Stores ``text``; ``received`` is how many bytes the run logged before it.

        Returns the size of ``text`` in bytes, all of which counts as received.
        """
        with self._lock(relative):
            return self._append(relative, text, received)

    def _append(self, relative: str, text: str, received: int) -> int:
        path, tail = self._paths(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode()
        head = b""
        if received < self.half:
            room = self.half - received
            cut = len(data) if len(data) <= room else _head_cut(data, room, received > 0)
            head, data = data[:cut], data[cut:]
        if head:
            # Concatenated gzip members are a valid gzip stream.
            with gzip.open(path, "ab") as fh:
                fh.write(head)
        if data:
            with tail.open("ab") as fh:
                fh.write(data)
            scratch = tail.with_name(tail.name + ".new")
            try:
                if tail.stat().st_size > 2 * self.half:
                    scratch.write_bytes(self._kept_tail(tail))
                    _retrying(lambda: os.replace(scratch, tail))
            except OSError as exc:
                # The text is stored already; trimming is lazy (reads keep only the
                # last half) and the next append tries again. Failing here would
                # make the worker send the same lines twice.
                with contextlib.suppress(OSError):
                    scratch.unlink(missing_ok=True)
                log.warning("cannot trim the tail of %s yet: %s", relative, exc)
        return len(head) + len(data)

    def truncated(self, relative: str, received: int) -> bool:
        """Whether text was cut out of the log; reads files but changes nothing."""
        with self._lock(relative):
            path, tail = self._paths(relative)
            if not tail.exists() or _merged(path).exists():
                return False
            return received - self._head_size(path) - len(self._kept_tail(tail)) > 0

    def finish(self, relative: str, received: int) -> None:
        """Moves the tail into the log after the run has ended; does nothing once done."""
        with self._lock(relative):
            path, tail = self._paths(relative)
            merged = _merged(path)
            if not tail.exists():
                self._remove_leftover(relative, merged)
                return
            if not merged.exists():
                data = self._kept_tail(tail)
                dropped = received - self._head_size(path) - len(data)
                with gzip.open(path, "ab") as fh:
                    if dropped > 0:
                        fh.write(truncation_marker(dropped))
                    fh.write(data)
                # Readers take the lock, so only another process (an antivirus scan,
                # say) can still hold the tail. Should it hold it past the retries, this
                # says the tail is in the log already: never shown or merged twice.
                merged.touch()
            self._remove_leftover(relative, tail, merged)

    def read(self, relative: str | None, received: int = 0) -> str:
        """The log as stored; while the run goes on, its head, a marker and its tail."""
        if not relative:
            return ""
        with self._lock(relative):
            path, tail = self._paths(relative)
            head = self._read_head(path)
            if not tail.exists() or _merged(path).exists():
                return head.decode(errors="replace")
            data = self._kept_tail(tail)
        dropped = received - len(head) - len(data)
        marker = truncation_marker(dropped) if dropped > 0 else b""
        return (head + marker + data).decode(errors="replace")

    @staticmethod
    def _remove_leftover(relative: str, *files: Path) -> None:
        """Remove what a finished merge left; the log is complete either way, so a
        failure only leaves files for a later finish or the log's deletion."""
        try:
            for file in files:
                _retrying(functools.partial(file.unlink, missing_ok=True))
        except OSError as exc:  # a held file is expected on Windows: no traceback then
            held = WINDOWS and isinstance(exc, PermissionError)
            log.warning("cannot remove leftovers of %s: %s", relative, exc, exc_info=not held)

    def delete(self, relative: str | None) -> None:
        """Removes a log and any unfinished tail; missing files are fine."""
        if not relative:
            return
        with self._lock(relative):
            path, tail = self._paths(relative)
            failed: OSError | None = None
            for p in (path, tail, tail.with_name(tail.name + ".new"), _merged(path)):
                try:  # every file, even when one of them is held
                    _retrying(functools.partial(p.unlink, missing_ok=True))
                except OSError as exc:
                    failed = failed or exc
            if failed is not None:
                raise failed

    def _kept_tail(self, tail: Path) -> bytes:
        """The tail file trimmed to what the log keeps; the file itself is trimmed lazily.

        Only the last half of the cap is read; the cut then moves forward to a line break.
        """
        with tail.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - self.half))
            data = fh.read()
        return data if size <= self.half else data[_tail_start(data, self.half) :]

    @staticmethod
    def _head_size(path: Path) -> int:
        """Decompressed size of the head, counted without holding it in memory."""
        if not path.exists():
            return 0
        size = 0
        with gzip.open(path, "rb") as fh:
            while chunk := fh.read(CHUNK):
                size += len(chunk)
        return size

    @staticmethod
    def _read_head(path: Path) -> bytes:
        if not path.exists():
            return b""
        with gzip.open(path, "rb") as fh:
            return fh.read()
