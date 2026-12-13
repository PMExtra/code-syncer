"""Run logs capped while written: head, marker, tail (REQ-AUD-07, design §14.3)."""

from __future__ import annotations

import gzip
from pathlib import Path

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
