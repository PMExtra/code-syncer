"""Credential inspections and connection tests (design §11.1, REQ-SRV-03/05, ADR-0012).

Tasks live in this process's memory only, plaintext token included until a worker
claims them: nothing is written to the database or logged. This relies on a single
Server instance (design §16.2).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from code_syncer.core.errors import ErrorCode
from code_syncer.core.policy import Access
from code_syncer.core.protocol import (
    CredentialSpec,
    CredentialTaskReport,
    CredentialTaskSpec,
    RemoteSpec,
    TokenInfo,
)
from code_syncer.core.providers import api_capable, full_api_scope, secret_digest
from code_syncer.server.errors import ApiError, unprocessable
from code_syncer.server.models import Credential, GitServer, Worker, new_id, utcnow
from code_syncer.server.security import constant_time_equals, generate_token
from code_syncer.server.services import credential_events, platform, policy
from code_syncer.server.services import runs as run_service
from code_syncer.server.services.jobs import (
    SUPPORTED_CREDENTIAL_KINDS,
    forget_source_state,
    normalize_repo_path,
)

if TYPE_CHECKING:
    from code_syncer.server.config import Settings
    from code_syncer.server.schemas import InspectionIn
    from code_syncer.server.security import Vault
    from code_syncer.server.team_scope import TeamContext

TASK_SECONDS = 60.0  # to be claimed and finished
RESULT_SECONDS = 60.0  # kept for the browser to read once finished
MAX_PER_TEAM = 20
MAX_TASKS = 1000  # open ones
MAX_STORED = 5000  # finished ones included, until their results are dropped
ONLINE_SECONDS = 60  # a worker seen this recently counts as online
ROTATE_SCOPES = frozenset({"api", "self_rotate"})


@dataclass
class Task:
    team_id: str
    zone_id: str
    provider: str
    base_url: str  # of the platform API: the HTTP(S) address
    ca_bundle: str | None
    credential: CredentialSpec | None  # dropped once a worker has it
    inspect_token: bool
    repo_path: str | None
    credential_id: str | None  # a saved credential being tested
    secret_version: int | None
    # What an unsaved credential was: an API integration proof must match it (§11.1).
    git_server_id: str = ""
    kind: str = ""
    secret_digest: str | None = None
    id: str = field(default_factory=new_id)
    created_at: datetime = field(default_factory=utcnow)
    deadline: float = field(default_factory=lambda: time.monotonic() + TASK_SECONDS)
    status: str = "pending"  # running, succeeded, failed, expired
    lease_token: str = ""
    finished: float | None = None
    report: CredentialTaskReport | None = None
    credential_updated: bool = False
    # Where ls-remote goes: by the credential's transport (design §8.9).
    repo_base: str = ""
    ssh_known_hosts: str | None = None

    @property
    def expires_at(self) -> datetime:
        return self.created_at + timedelta(seconds=TASK_SECONDS)

    @property
    def open(self) -> bool:
        return self.status in ("pending", "running")


class TaskStore:
    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}
        self._lock = threading.Lock()

    def _sweep(self, now: float) -> None:
        for task in list(self.tasks.values()):
            if task.open and now >= task.deadline:
                task.status, task.finished, task.credential = "expired", now, None
            if task.finished is not None and now - task.finished >= RESULT_SECONDS:
                del self.tasks[task.id]

    def add(self, task: Task) -> None:
        with self._lock:
            self._sweep(time.monotonic())
            open_tasks = [t for t in self.tasks.values() if t.open]
            if (
                len(self.tasks) >= MAX_STORED
                or len(open_tasks) >= MAX_TASKS
                or (sum(1 for t in open_tasks if t.team_id == task.team_id) >= MAX_PER_TEAM)
            ):
                raise ApiError(429, "TOO_MANY_REQUESTS", "too many credential inspections")
            self.tasks[task.id] = task

    def get(self, team_id: str, task_id: str) -> Task | None:
        with self._lock:
            self._sweep(time.monotonic())
            task = self.tasks.get(task_id)
            return task if task is not None and task.team_id == team_id else None

    def claim(self, worker: Worker, limit: int) -> list[tuple[Task, CredentialSpec, str]]:
        """Hand pending tasks of the worker's zones out, oldest first."""
        zones = set(worker.zones or [])
        out: list[tuple[Task, CredentialSpec, str]] = []
        with self._lock:
            self._sweep(time.monotonic())
            for task in sorted(self.tasks.values(), key=lambda t: t.created_at):
                if len(out) >= limit:
                    break
                if task.status != "pending" or task.credential is None:
                    continue
                if not worker.all_zones and task.zone_id not in zones:
                    continue
                token = generate_token()
                task.status, task.lease_token = "running", token
                out.append((task, task.credential, token))
                task.credential = None  # the plaintext leaves with the worker
        return out

    def finish(self, task_id: str, lease_token: str) -> Task | None:
        """The running task this lease names, now finished; None if it is not."""
        with self._lock:
            now = time.monotonic()
            self._sweep(now)
            task = self.tasks.get(task_id)
            if (
                task is None
                or task.status != "running"
                or not constant_time_equals(task.lease_token, lease_token)
            ):
                return None
            task.status, task.finished = "finishing", now
            return task


store = TaskStore()


# ---- creating ---------------------------------------------------------------


def is_online(worker: Worker) -> bool:
    """Active and in touch with the Server within the last ``ONLINE_SECONDS``."""
    return (
        worker.deleted_at is None
        and worker.status == "active"
        and worker.last_seen_at is not None
        and worker.last_seen_at >= utcnow() - timedelta(seconds=ONLINE_SECONDS)
    )


def _online_worker(db: Session, zone_id: str) -> bool:
    since = utcnow() - timedelta(seconds=ONLINE_SECONDS)
    workers = db.scalars(
        select(Worker).where(
            Worker.deleted_at.is_(None),
            Worker.status == "active",
            Worker.last_seen_at >= since,
        )
    )
    return any(w.all_zones or zone_id in (w.zones or []) for w in workers)


def _usable_server(ctx: TeamContext, server_id: str) -> GitServer:
    server = ctx.db.get(GitServer, server_id)
    level = (
        policy.team_access(ctx.db, ctx.team_id, [server]).get(server.id, Access.HIDDEN)
        if server is not None
        else Access.HIDDEN
    )
    if server is None or level == Access.HIDDEN:
        raise unprocessable("unknown git server")  # hidden looks absent (ADR-0019)
    if level < Access.READ:
        raise unprocessable(f"the team has {level.label} access to this git server; read needed")
    return server


def create(ctx: TeamContext, body: InspectionIn, vault: Vault) -> Task:
    if body.credential_id is not None:
        cred = ctx.get(Credential, body.credential_id, "credential")
        server = _usable_server(ctx, cred.git_server_id)
        kind, username, version = cred.kind, cred.username, cred.secret_version
        secret = vault.decrypt(cred.secret_ciphertext, cred.key_version, f"credential:{cred.id}")
        saved_api, digest = cred.api_enabled and api_capable(server.provider), None
    else:
        assert body.git_server_id is not None and body.secret is not None  # noqa: S101
        server = _usable_server(ctx, body.git_server_id)
        kind, username, version, secret = body.kind, body.username, None, body.secret
        saved_api, digest = False, secret_digest(body.secret)
    if kind not in SUPPORTED_CREDENTIAL_KINDS:
        raise unprocessable(f"credential kind {kind} is not supported yet")
    repo_path = normalize_repo_path(body.repo_path) if body.repo_path is not None else None
    # The platform API only for credentials that use it, or are about to (ADR-0020).
    inspect_token = body.api if body.api is not None else saved_api
    if inspect_token and not (kind == "token" and api_capable(server.provider)):
        raise unprocessable("API integration needs a token on a platform with an API")
    if not inspect_token and repo_path is None:
        raise unprocessable("nothing to check without a repository path for this credential")
    try:
        repo_base, login, known_hosts = run_service.transport(
            kind, username, server.http_url, server.ssh_url, server.ssh_known_hosts
        )
    except ValueError as exc:
        raise unprocessable(f"git server {server.name}: {exc}") from exc
    if not _online_worker(ctx.db, server.zone_id):
        raise ApiError(409, "NO_WORKER", "no online worker covers this git server's zone")
    task = Task(
        team_id=ctx.team_id,
        zone_id=server.zone_id,
        provider=server.provider,
        base_url=server.http_url or "",
        ca_bundle=server.ca_bundle,
        credential=CredentialSpec(kind=kind, username=login, secret=secret),
        repo_base=repo_base,
        ssh_known_hosts=known_hosts,
        inspect_token=inspect_token,
        repo_path=repo_path,
        credential_id=body.credential_id,
        secret_version=version,
        git_server_id=server.id,
        kind=kind,
        secret_digest=digest,
    )
    store.add(task)
    return task


def api_proof(
    ctx: TeamContext,
    inspection_id: str | None,
    server: GitServer,
    kind: str,
    *,
    secret: str | None = None,
    credential: Credential | None = None,
) -> TokenInfo:
    """The token an inspection found fit for API integration (ADR-0020, design §11.1).

    The inspection must have called the platform API on exactly the token being saved:
    ``secret`` for a new one, else the current secret of ``credential``.
    """
    scope = full_api_scope(server.provider)
    if kind != "token" or not api_capable(server.provider) or scope is None:
        raise unprocessable("API integration needs a token on a platform with an API")
    task = store.get(ctx.team_id, inspection_id) if inspection_id else None
    if task is None:
        raise unprocessable("API integration needs a recent inspection of this token")
    if secret is not None:
        same = (
            task.credential_id is None
            and task.git_server_id == server.id
            and task.kind == kind
            and task.secret_digest is not None
            and constant_time_equals(task.secret_digest, secret_digest(secret))
        )
    else:
        same = (
            credential is not None
            and task.credential_id == credential.id
            and task.secret_version == credential.secret_version
        )
    if not same:
        raise unprocessable("the inspection was not of the token being saved")
    report = task.report
    token = report.token if report is not None else None
    if task.status != "succeeded" or not task.inspect_token or token is None:
        raise unprocessable("API integration needs an inspection that reached the platform API")
    if scope not in token.scopes:
        raise unprocessable(f"API integration needs a token with the {scope} scope")
    return token


# ---- the worker side --------------------------------------------------------


def claim(worker: Worker, limit: int) -> list[CredentialTaskSpec]:
    if worker.status != "active" or limit <= 0:
        return []
    specs = []
    for task, credential, token in store.claim(worker, limit):
        remote = None
        if task.repo_path is not None:
            remote = RemoteSpec(
                id=task.id,
                role="source",
                name="test",
                url=f"{task.repo_base}/{task.repo_path}",
                provider=task.provider,
                ca_bundle=task.ca_bundle,
                ssh_known_hosts=task.ssh_known_hosts,
                credential=credential,
            )
        specs.append(
            CredentialTaskSpec(
                task_id=task.id,
                lease_token=token,
                lease_seconds=max(int(task.deadline - time.monotonic()), 1),
                provider=task.provider,
                base_url=task.base_url,
                ca_bundle=task.ca_bundle,
                credential=credential,
                inspect_token=task.inspect_token,
                remote=remote,
            )
        )
    return specs


def succeeded(report: CredentialTaskReport) -> bool:
    return report.error_code is None and (report.token is None or report.token.active)


def report(
    db: Session, task_id: str, body: CredentialTaskReport, settings: Settings
) -> tuple[Task, bool]:
    """Take the report and write it onto a tested credential; the caller commits, then
    calls ``complete`` so that readers never see an outcome that was not stored."""
    task = store.finish(task_id, body.lease_token)
    if task is None:
        raise ApiError(409, "LEASE_INVALID", "credential task is not running; drop it")
    try:
        updated = task.credential_id is not None and _record(db, task, body, settings)
    except Exception:
        complete(task, body, updated=False)
        raise
    return task, updated


def complete(task: Task, body: CredentialTaskReport, *, updated: bool) -> None:
    task.credential_updated = updated
    task.report = body
    task.status = "succeeded" if succeeded(body) else "failed"


def _record(db: Session, task: Task, body: CredentialTaskReport, settings: Settings) -> bool:
    """Write the outcome onto the tested credential unless it changed meanwhile."""
    assert task.credential_id is not None  # noqa: S101
    # Locked: a save bumping the version cannot slip in between check and write.
    if not platform.lock_live(db, Credential, task.credential_id):
        return False
    cred = db.get(Credential, task.credential_id)
    if cred is None:
        return False
    db.refresh(cred)
    if run_service.changed_since(cred, task.secret_version):
        return False
    cred.last_checked_at = utcnow()
    rejected = body.error_code == ErrorCode.AUTH_FAILED or (
        body.token is not None and not body.token.active
    )
    if rejected:
        cred.status = "invalid"
        cred.last_error = body.error_message or "token is not active"
        credential_events.invalid(db, cred, settings)
    elif succeeded(body) or body.connected:
        # Listing a repository proves the credential works for git, even when the
        # platform would not describe the token (e.g. a read_repository-only token).
        if cred.status == "invalid":
            forget_source_state(db, cred.id)  # what it failed on can now be synced
        cred.status = "valid"
        cred.last_error = body.error_message or None
        credential_events.cleared(db, cred.id, credential_events.INVALID)
        if body.token is not None and cred.api_enabled:
            # Only a credential using the API takes its expiry from it (ADR-0020).
            cred.expires_at = token_expiry(body.token)
            scope = full_api_scope(task.provider)
            if scope is not None and scope not in body.token.scopes:
                cred.last_error = f"API integration needs the {scope} scope; the token lacks it"

    else:
        cred.last_error = body.error_message or str(body.error_code)
    return True


def token_expiry(token: TokenInfo) -> datetime | None:
    """GitLab tokens stop working at the start of their expiry date (UTC)."""
    if token.expires_at is None:
        return None
    return datetime.combine(token.expires_at, dtime(0, 0), tzinfo=UTC)


def can_rotate(token: TokenInfo) -> bool:
    return bool(ROTATE_SCOPES & set(token.scopes))
