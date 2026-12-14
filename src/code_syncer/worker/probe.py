"""Polling probes on the worker: list the source's refs, report their fingerprint.

A probe never touches the cache repository or a target (design §9.5).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import ProbeReport, ProbeSpec
from code_syncer.worker.executor import fingerprint, make_rules, parse_ls_remote
from code_syncer.worker.git import Canceled, Control, GitError, GitSession

log = logging.getLogger(__name__)
# Leave room within the probe lease to deliver the report.
PROBE_TIME_SHARE = 0.75


def run_probe(
    spec: ProbeSpec, cancel: threading.Event | None = None, scratch: Path | None = None
) -> ProbeReport:
    """``cancel`` ends the probe's git early (a stopping worker)."""
    secret = spec.source.credential.secret
    control = Control(
        time.monotonic() + spec.lease_seconds * PROBE_TIME_SHARE, cancel or threading.Event()
    )
    report = ProbeReport(lease_token=spec.lease_token, revision=spec.revision)
    try:
        git = GitSession(
            control, lambda line: log.debug("probe %s: %s", spec.job_id, line), [secret], scratch
        )
    except OSError as exc:
        report.error_code = ErrorCode.INTERNAL_ERROR
        report.error_message = f"worker cannot prepare scratch space: {type(exc).__name__}"
        return report
    try:
        out = git.run(["ls-remote", spec.source.url], cwd=git.root, remote=spec.source, quiet=True)
        report.fingerprint = fingerprint(make_rules(spec.rules), parse_ls_remote(out.stdout))
    except GitError as exc:
        report.error_code = exc.code
        report.error_message = exc.message
    except Canceled:  # the worker is stopping and drops the report; keep it well-formed
        report.error_code = ErrorCode.CANCELED
        report.error_message = "probe canceled"
    except Exception as exc:  # git missing, scratch space gone: report, don't vanish
        log.exception("probe of job %s failed unexpectedly", spec.job_id)
        report.error_code = ErrorCode.INTERNAL_ERROR
        report.error_message = f"worker cannot probe: {type(exc).__name__}"
    finally:
        git.close()
    return report
