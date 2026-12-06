"""Credential tasks on the worker: inspect a token, test a connection (design §11.1)."""

from __future__ import annotations

import logging
import time

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import CredentialTaskReport, CredentialTaskSpec
from code_syncer.core.redact import redact
from code_syncer.worker.git import Canceled, Control, GitError, GitSession
from code_syncer.worker.platform_api import PLATFORM_APIS, PlatformError, http_client

log = logging.getLogger(__name__)
TIME_SHARE = 0.75  # leave room within the lease to deliver the report


def run_credential_task(spec: CredentialTaskSpec) -> CredentialTaskReport:
    """Never raises: whatever happens becomes the report."""
    secret = spec.credential.secret
    report = CredentialTaskReport(lease_token=spec.lease_token)
    deadline = time.monotonic() + spec.lease_seconds * TIME_SHARE
    try:
        if spec.inspect_token:
            _inspect(spec, report, deadline)
            if report.error_code == ErrorCode.AUTH_FAILED:
                return report  # a rejected token cannot list a repository either
            # Otherwise, e.g. 403 for a read_repository-only token, git may still work.
        if spec.remote is not None:
            _list(spec, report, deadline)
    except Exception as exc:
        log.exception("credential task %s failed unexpectedly", spec.task_id)
        report.error_code = ErrorCode.INTERNAL_ERROR
        report.error_message = f"worker cannot run the check: {type(exc).__name__}"
    finally:
        report.error_message = redact(report.error_message, [secret])
    return report


def _inspect(spec: CredentialTaskSpec, report: CredentialTaskReport, deadline: float) -> None:
    api = PLATFORM_APIS.get(spec.provider)
    if api is None:
        report.error_code = ErrorCode.INTERNAL_ERROR
        report.error_message = f"this worker cannot inspect {spec.provider} tokens"
        return
    timeout = max(deadline - time.monotonic(), 1.0)
    try:
        with http_client(spec.ca_bundle, timeout) as client:
            report.token = api.inspect_token(client, spec.base_url, spec.credential.secret)
    except PlatformError as exc:
        report.error_code, report.error_message = exc.code, exc.message
        return
    if not report.token.active:
        report.error_code = ErrorCode.AUTH_FAILED
        report.error_message = "the token is revoked or inactive"


def _list(spec: CredentialTaskSpec, report: CredentialTaskReport, deadline: float) -> None:
    assert spec.remote is not None  # noqa: S101
    git = GitSession(
        Control(deadline=deadline),
        lambda line: log.debug("credential task %s: %s", spec.task_id, line),
        [spec.credential.secret],
    )
    try:
        git.run(["ls-remote", spec.remote.url], cwd=git.root, remote=spec.remote, quiet=True)
        report.connected = True
    except GitError as exc:  # outranks an inspection error: it is what syncing will hit
        report.connected = False
        report.error_code, report.error_message = exc.code, exc.message
    except Canceled:
        report.connected = False
        report.error_code, report.error_message = ErrorCode.TIMEOUT, "the check timed out"
    finally:
        git.close()
