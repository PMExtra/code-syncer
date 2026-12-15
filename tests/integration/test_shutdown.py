"""SIGTERM, and Ctrl+Break on Windows, stop a service as Ctrl+C does (design §9.3,
§18.1; REQ-NFR-02, ADR-0026).

systemctl stop and docker stop send SIGTERM; without a handler Python would die at
once and skip ending and reporting the runs in progress.
"""

from __future__ import annotations

from pathlib import Path

from tests.integration.ports import free_port
from tests.integration.processes import Proc


def test_worker_stops_cleanly_on_sigterm_req_nfr_02(tmp_path: Path) -> None:
    worker = Proc(
        # Nothing listens there: the worker keeps retrying until it is told to stop.
        ["worker", "--server-url", "http://127.0.0.1:9"],
        {
            "CODE_SYNCER_WORKER__TOKEN": "t" * 40,
            "CODE_SYNCER_WORKER__CACHE_DIR": str(tmp_path / "cache"),
        },
    )
    try:
        worker.wait_for(r"server unreachable")  # its handler is in place by now
        worker.interrupt()
        assert worker.proc.wait(timeout=30) == 0, worker.drain()
    finally:
        worker.stop()
    assert "Traceback" not in worker.drain()


def test_all_in_one_stops_its_worker_while_still_serving_req_nfr_02(
    tmp_path: Path, master_key_env: str, database_url: str
) -> None:
    """The built-in Worker reports its interrupted runs to this very Server: it must
    stop before the Server does (design §9.3)."""
    port = free_port()
    server = Proc(
        ["all-in-one", "--data-dir", str(tmp_path / "data"), "--port", str(port)],
        {"CODE_SYNCER_MASTER_KEY": master_key_env, "CODE_SYNCER_DATABASE__URL": database_url},
    )
    try:
        server.wait_for(r"Uvicorn running")
        server.interrupt()
        server.wait_for(r"built-in worker stopped")
        server.wait_for(r"Shutting down")
        assert server.proc.wait(timeout=30) == 0, server.drain()
    finally:
        server.stop()
    assert "Traceback" not in server.drain()
