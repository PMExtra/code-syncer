"""Worker side of polling probes (design §9.5)."""

from __future__ import annotations

import subprocess

import pytest

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import CredentialSpec, ProbeSpec, RemoteSpec, RuleSpec
from code_syncer.worker.probe import run_probe


def _spec() -> ProbeSpec:
    return ProbeSpec(
        job_id="j",
        revision=3,
        source=RemoteSpec(
            id="s",
            role="source",
            name="s",
            url="https://git.invalid/src.git",
            provider="generic",
            credential=CredentialSpec(kind="token", username="u", secret="s3cret"),
        ),
        rules=[RuleSpec(key="r", source_pattern="refs/heads/*", target_pattern="refs/heads/*")],
        lease_token="t",
        lease_seconds=120,
    )


def test_unexpected_failure_is_still_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker without git must say so, not leave the probe to lapse unexplained."""

    def no_git(*_: object, **__: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "Popen", no_git)
    report = run_probe(_spec())
    assert (report.lease_token, report.revision) == ("t", 3)
    assert report.fingerprint is None and report.error_code is ErrorCode.INTERNAL_ERROR
    assert "s3cret" not in report.error_message
