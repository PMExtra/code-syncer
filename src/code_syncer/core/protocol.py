"""Worker protocol models (design §10). Only additive, backward-compatible changes."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field

from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import RunStatus
from code_syncer.core.plan import Action, ItemStatus
from code_syncer.core.rules import NonFastForward

PROTOCOL_VERSION = 1
SUPPORTED_PROTOCOL_VERSIONS = frozenset({PROTOCOL_VERSION, PROTOCOL_VERSION - 1}) - {0}
PROTOCOL_HEADER = "X-Code-Syncer-Protocol"


class HeartbeatRequest(BaseModel):
    version: str
    running: int = 0
    tls_verify: str | None = None  # how this worker verifies the Server (design §12.3)


class ClaimRequest(BaseModel):
    max_runs: int = Field(default=1, ge=0, le=64)
    # Polling probes this worker takes besides runs; older workers send none (design §9.5).
    max_probes: int = Field(default=0, ge=0, le=64)
    # Credential inspections and connection tests (design §11.1); older workers send none.
    max_credential_tasks: int = Field(default=0, ge=0, le=16)


class CredentialSpec(BaseModel):
    kind: str
    username: str
    secret: str


class RemoteSpec(BaseModel):
    id: str
    role: str
    name: str
    url: str
    provider: str
    ca_bundle: str | None = None
    # SSH remotes (design §8.9): the server's host keys, as saved.
    ssh_known_hosts: str | None = None
    credential: CredentialSpec


class RuleSpec(BaseModel):
    key: str
    source_pattern: str
    target_pattern: str
    excludes: list[str] = []
    non_ff: NonFastForward = NonFastForward.REJECT
    prune: bool = False
    targets: list[str] | None = None


class RunSpec(BaseModel):
    run_id: str
    job_id: str
    revision: int
    dry_run: bool = False
    scope: list[str] | None = None
    remotes: list[RemoteSpec]
    rules: list[RuleSpec]
    lease_token: str
    lease_seconds: int
    timeout_seconds: int


class ProbeSpec(BaseModel):
    """List the source's refs and report their fingerprint (design §9.5)."""

    job_id: str
    revision: int
    source: RemoteSpec
    rules: list[RuleSpec]
    lease_token: str
    lease_seconds: int


class CredentialTaskSpec(BaseModel):
    """Inspect a token through the platform API and/or list a repository (design §11.1)."""

    task_id: str
    lease_token: str
    lease_seconds: int
    provider: str
    base_url: str  # the git server's HTTP address; platform APIs live below it
    ca_bundle: str | None = None
    credential: CredentialSpec
    inspect_token: bool = False
    remote: RemoteSpec | None = None  # ls-remote this repository when given


class ClaimResponse(BaseModel):
    runs: list[RunSpec] = []
    probes: list[ProbeSpec] = []
    credential_tasks: list[CredentialTaskSpec] = []


class TokenInfo(BaseModel):
    name: str = ""
    active: bool
    expires_at: date | None = None  # None: never expires
    scopes: list[str] = []


class CredentialTaskReport(BaseModel):
    lease_token: str
    token: TokenInfo | None = None  # when the token was inspected successfully
    connected: bool | None = None  # when a repository was listed: whether it worked
    error_code: ErrorCode | None = None
    error_message: str = ""


class ProbeReport(BaseModel):
    lease_token: str
    revision: int  # the ProbeSpec's revision: whose source credential was used
    fingerprint: str | None = None  # None when the probe failed
    error_code: ErrorCode | None = None
    error_message: str = ""


class ProbeResultResponse(BaseModel):
    triggered: bool  # whether the probe queued (or merged into) a poll run


class LeaseRequest(BaseModel):
    lease_token: str


class LeaseResponse(BaseModel):
    lease_expires_in: int
    cancel: bool = False


class LogRequest(BaseModel):
    lease_token: str
    text: str


class RefResultReport(BaseModel):
    target_remote_id: str
    rule_key: str
    source_ref: str
    source_sha: str | None
    target_ref: str
    old_sha: str | None
    new_sha: str | None
    action: Action
    status: ItemStatus
    reason_code: ErrorCode | None = None
    message: str = ""


class RunResultReport(BaseModel):
    lease_token: str
    canceled: bool = False
    error_code: ErrorCode | None = None
    error_message: str = ""
    error_remote_id: str | None = None
    source_fingerprint: str | None = None
    # When both sides' refs were read; the scan time of every ref result (design §14.4).
    scanned_at: datetime | None = None
    ref_results: list[RefResultReport] = []


class RunResultResponse(BaseModel):
    status: RunStatus
