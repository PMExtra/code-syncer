"""Run logs capped while written: head, marker, tail (REQ-AUD-07, design §14.3)."""

from __future__ import annotations

import gzip
import os
import threading
from pathlib import Path

import pytest

from code_syncer.server.run_logs import RunLogStore, truncation_marker

REL = "2026/12/run.log.gz"


def _write(store: RunLogStore, chunks: list[str]) -> int:
    received = 0
    for chunk in chunks:
        received += store.append(REL, chunk, received)
    return received


def test_small_log_is_kept_whole_req_aud_07(tmp_path: Path) -> None:
    store = RunLogStore(tmp_path, max_bytes=1000)
    received = _write(store, ["line 1\n", "line 2\n"])
    assert received == 14
    assert not (tmp_path / (REL + ".tail")).exists()
    assert store.truncated(REL, received) is False
    store.finish(REL, received)
    assert store.read(REL, received) == "line 1\nline 2\n"


def test_long_log_keeps_head_and_tail_req_aud_07(tmp_path: Path) -> None:
    store = RunLogStore(tmp_path, max_bytes=200)
    lines = [f"line {i:03d}\n" for i in range(100)]  # 9 bytes each, 900 in total
    received = _write(store, lines)
    assert received == 900

    # While the run goes on, the log reads as head, marker and the latest tail.
    live = store.read(REL, received)
    assert live.startswith("line 000\n")
    assert live.endswith("line 099\n")
    assert "bytes truncated ...]" in live
    assert len(live.encode()) < 200 + 100

    assert store.truncated(REL, received) is True
    store.finish(REL, received)
    assert not (tmp_path / (REL + ".tail")).exists()
    final = store.read(REL, received)
    assert final == live  # the same text once the tail joins the gzip file
    with gzip.open(tmp_path / REL, "rt") as fh:
        assert fh.read() == final
    store.finish(REL, received)  # once merged, finishing again changes nothing
    assert store.read(REL, received) == final

    head, _, tail = final.partition("\n[... ")
    dropped = int(tail.split(" ", 1)[0])
    kept_tail = tail.split("...]\n", 1)[1]
    # Nothing is lost silently: kept head + dropped + kept tail is what was received.
    assert len(head) + dropped + len(kept_tail) == received
    # Cuts land on line breaks.
    assert head.endswith("\n")
    assert all(len(line) == 8 for line in (head + kept_tail).splitlines())
    assert len(head) <= 100 and len(kept_tail) <= 100


def test_cut_without_line_breaks_keeps_utf8_whole_req_aud_07(tmp_path: Path) -> None:
    store = RunLogStore(tmp_path, max_bytes=101)
    received = _write(store, ["é" * 200])  # 2 bytes each, no line breaks
    assert store.truncated(REL, received) is True
    store.finish(REL, received)
    text = store.read(REL, received)
    assert "�" not in text
    head, marker_and_tail = text.split("\n", 1)
    assert set(head) == {"é"} and len(head.encode()) <= 50
    dropped = received - len(head.encode()) - len(marker_and_tail.split("\n", 1)[1].encode())
    assert marker_and_tail.startswith(truncation_marker(dropped).decode()[1:])


def test_delete_removes_log_and_tail_req_aud_07(tmp_path: Path) -> None:
    store = RunLogStore(tmp_path, max_bytes=20)
    _write(store, ["x" * 50])
    assert (tmp_path / REL).exists() and (tmp_path / (REL + ".tail")).exists()
    store.delete(REL)
    assert not (tmp_path / REL).exists() and not (tmp_path / (REL + ".tail")).exists()
    store.delete(REL)  # already gone: fine
    store.delete(None)


def test_tail_is_trimmed_while_written_req_aud_07(tmp_path: Path) -> None:
    store = RunLogStore(tmp_path, max_bytes=2000)
    received = _write(store, [f"{i:09d}\n" for i in range(2000)])  # 20 kB, 10 per line
    tail = tmp_path / (REL + ".tail")
    assert tail.stat().st_size <= 2 * 1000 + 10  # never far beyond twice the half
    text = store.read(REL, received)
    assert text.endswith("000001999\n") and len(text.encode()) <= 2000 + 40


def test_a_log_can_be_read_while_its_run_writes_and_ends_req_aud_01_req_nfr_01(
    tmp_path: Path,
) -> None:
    """Readers (the run page) while the run appends past the cap, ends and is deleted:
    without one caller at a time a read failed as the tail went away, and on Windows
    the writer could not rename or delete the tail a reader held open."""
    # As in the Server: the API, the end of a run and retention each have a store.
    store = RunLogStore(tmp_path, max_bytes=64 * 1024)
    ender = RunLogStore(tmp_path, max_bytes=64 * 1024)
    errors: list[BaseException] = []
    for n in range(6):
        relative = f"2026/12/run{n}.log.gz"
        stop = threading.Event()

        def read(relative: str = relative, stop: threading.Event = stop) -> None:
            while not stop.is_set():
                try:
                    store.read(relative, 10**9)
                    store.truncated(relative, 10**9)
                except BaseException as exc:
                    errors.append(exc)

        readers = [threading.Thread(target=read) for _ in range(2)]
        for thread in readers:
            thread.start()
        try:
            received = 0
            for i in range(400):
                received += store.append(relative, f"line {i} {'x' * 300}\n", received)
            ender.finish(relative, received)
            if n % 2:
                RunLogStore(tmp_path).delete(relative)
        finally:
            stop.set()
            for thread in readers:
                thread.join()
    assert errors == []


def test_renames_and_deletes_wait_out_another_process_on_windows_req_nfr_01(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An antivirus scan or a backup may hold a log file for a moment."""
    import code_syncer.server.run_logs as run_logs

    monkeypatch.setattr(run_logs, "RETRY_SECONDS", 0)
    monkeypatch.setattr(run_logs, "WINDOWS", True)
    calls: list[int] = []

    def busy_twice() -> None:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")

    run_logs._retrying(busy_twice)
    assert len(calls) == 3

    def always_busy() -> None:
        raise PermissionError("in use")

    with pytest.raises(PermissionError):
        run_logs._retrying(always_busy)
    monkeypatch.setattr(run_logs, "WINDOWS", False)
    calls.clear()
    with pytest.raises(PermissionError):  # POSIX: a permission error is not transient
        run_logs._retrying(busy_twice)
    assert len(calls) == 1


def test_delete_removes_what_a_failed_rename_left_req_aud_07(tmp_path: Path) -> None:
    store = RunLogStore(tmp_path, max_bytes=64)
    received = _write(store, [f"line {i}\n" for i in range(30)])
    folder = tmp_path / "2026" / "12"
    (folder / "run.log.gz.tail.new").write_bytes(b"x")
    assert received > 0
    store.delete(REL)
    assert list(folder.iterdir()) == []


def test_a_merged_tail_that_cannot_be_removed_is_not_shown_twice_req_aud_01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows another process may hold the tail past the retries: the log is
    complete and reads once, a later finish only removes the leftover, and delete
    takes all of it."""
    import code_syncer.server.run_logs as run_logs

    store = RunLogStore(tmp_path, max_bytes=64)
    received = _write(store, [f"line {i}\n" for i in range(300)])
    with monkeypatch.context() as patch:
        patch.setattr(run_logs, "RETRY_SECONDS", 0)
        real_unlink = Path.unlink

        def held(self: Path, missing_ok: bool = False) -> None:
            if self.name.endswith(".tail"):
                raise PermissionError("in use")
            real_unlink(self, missing_ok=missing_ok)

        patch.setattr(Path, "unlink", held)
        store.finish(REL, received)  # no error: the log is complete
    done = store.read(REL, received)
    assert done.count("line 299") == 1 and "truncated" in done
    assert not store.truncated(REL, received)
    store.finish(REL, received)  # removes the leftover, merges nothing again
    assert store.read(REL, received) == done
    assert sorted(p.name for p in (tmp_path / REL).parent.iterdir()) == ["run.log.gz"]
    store.delete(REL)
    assert list((tmp_path / REL).parent.iterdir()) == []


def test_delete_tries_every_file_when_one_is_held_req_aud_07(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import code_syncer.server.run_logs as run_logs

    store = RunLogStore(tmp_path, max_bytes=64)
    _write(store, [f"line {i}\n" for i in range(300)])
    folder = (tmp_path / REL).parent
    (folder / "run.log.gz.merged").touch()
    real_unlink = Path.unlink

    def held(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".tail"):
            raise PermissionError("in use")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(run_logs, "RETRY_SECONDS", 0)
        patch.setattr(Path, "unlink", held)
        with pytest.raises(PermissionError):
            store.delete(REL)
    assert sorted(p.name for p in folder.iterdir()) == ["run.log.gz.tail"]


def test_a_held_marker_left_alone_does_not_fail_finish_req_aud_01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import code_syncer.server.run_logs as run_logs

    store = RunLogStore(tmp_path, max_bytes=64)
    received = _write(store, [f"line {i}\n" for i in range(300)])
    store.finish(REL, received)
    done = store.read(REL, received)
    marker = tmp_path / (REL + ".merged")
    marker.touch()  # left by an earlier finish, the tail gone already
    real_unlink = Path.unlink

    def held(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".merged"):
            raise PermissionError("in use")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(run_logs, "RETRY_SECONDS", 0)
        patch.setattr(run_logs, "WINDOWS", True)
        patch.setattr(Path, "unlink", held)
        store.finish(REL, received)  # logs, does not raise
    assert marker.exists() and store.read(REL, received) == done
    [warning] = [r for r in caplog.records if "leftovers" in r.getMessage()]
    assert not warning.exc_info  # expected on Windows: no traceback
    store.finish(REL, received)
    assert not marker.exists()


def test_a_tail_that_cannot_be_trimmed_keeps_the_append_req_aud_01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trimming waits for the next append: failing the append would make the worker
    send the same lines again and store them twice."""
    import code_syncer.server.run_logs as run_logs

    store = RunLogStore(tmp_path, max_bytes=64)
    received = _write(store, [f"line {i}\n" for i in range(20)])
    real_replace = os.replace

    def held(src: object, dst: object) -> None:
        if str(dst).endswith(".tail"):
            raise PermissionError("in use")
        real_replace(src, dst)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(run_logs, "RETRY_SECONDS", 0)
        patch.setattr(os, "replace", held)
        received += store.append(REL, "line 20\n", received)  # no error
    received += store.append(REL, "line 21\n", received)  # trims now
    text = store.read(REL, received)
    assert text.count("line 21") == 1 and "truncated" in text
    assert not list((tmp_path / REL).parent.glob("*.new"))
