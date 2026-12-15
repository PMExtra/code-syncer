"""Ports for servers that a test starts and then connects to (design §16.1).

Asking the system for a free port (binding port 0) and closing it again leaves a gap
until the server binds it, during which the system may hand the same port to another
process: under pytest-xdist the other workers bind and connect all the time. So ports
come from below the default ephemeral ranges (Linux 32768+, Windows 49152+), which the
system does not hand out by itself, and each xdist worker of a run takes its own share
of them. Each share is walked from a random point, so that two runs on one host
(separate checkouts, or SQLite and PostgreSQL side by side) seldom meet.

The check binds 127.0.0.1 only: enough for the servers here, which listen on loopback
addresses. For sshd in WSL1 it is the Windows stack as well; under WSL2 the share
alone keeps workers apart.
"""

from __future__ import annotations

import os
import random
import socket

LOW, HIGH = 20000, 32768


def _share() -> range:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    count = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    index = int(worker.removeprefix("gw")) if worker.startswith("gw") else 0
    # A worker that replaces a crashed one is numbered past the count: wrap it onto a
    # live worker's share, which keeps it out of the ephemeral range.
    index %= count
    size = (HIGH - LOW) // count
    return range(LOW + index * size, LOW + (index + 1) * size)


_SHARE = _share()
_next = random.randrange(len(_SHARE))


def free_port() -> int:
    """The next port of this worker's share that nothing listens on right now."""
    global _next
    for _ in range(len(_SHARE)):
        port = _SHARE[_next]
        _next = (_next + 1) % len(_SHARE)
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("no free port in this worker's share")
