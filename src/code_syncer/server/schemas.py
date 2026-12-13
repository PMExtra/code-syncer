"""API request and response models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from code_syncer.core.rules import NonFastForward

Name = Field(min_length=1, max_length=100)
Slug = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
Access = Literal["hidden", "visible", "read", "write"]
RoleName = Literal["owner", "maintainer", "operator", "viewer"]


class OrmModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


# ---- auth -----------------------------------------------------------------


class LoginIn(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)


class PasswordChangeIn(BaseModel):
    old_password: str
    new_password: str = Field(min_length=10, max_length=200)


class UserOut(OrmModel):
    id: str
    username: str
    display_name: str
    email: str
    is_platform_admin: bool
    must_change_password: bool
    status: str


class TeamMembershipOut(BaseModel):
    slug: str
    name: str
    role: RoleName


class MeOut(BaseModel):
    user: UserOut
    teams: list[TeamMembershipOut]
    csrf_token: str


# ---- admin ----------------------------------------------------------------


class UserIn(BaseModel):
    username: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.@-]+$")
    display_name: str = ""
    email: str = ""
    is_platform_admin: bool = False


class UserUpdate(BaseModel):
    display_name: str | None = None
    email: str | None = None
    is_platform_admin: bool | None = None
    status: Literal["active", "disabled"] | None = None


class PasswordResetOut(BaseModel):
    password: str


class UserCreatedOut(BaseModel):
    user: UserOut
    initial_password: str


class TeamIn(BaseModel):
    slug: str = Slug
    name: str = Field(min_length=1, max_length=200)


class TeamUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)


class TeamOut(OrmModel):
    id: str
    slug: str
    name: str
    status: str
    created_at: datetime


class MemberIn(BaseModel):
    username: str
    role: RoleName


class MemberOut(BaseModel):
    user_id: str
    username: str
    role: RoleName


QueueReason = Literal["scheduled", "job_busy", "no_worker", "waiting"]


class AdminRunOut(BaseModel):
    """Run status metadata for platform admins (design §5.1): no results, logs or config."""

    id: str
    team_id: str
    team: str  # slug; a deleted team's slug may be in use again
    team_deleted: bool
    job_id: str
    job_name: str
    status: str
    error_code: str | None
    error_message: str | None
    worker: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    queue_reason: QueueReason | None = None


class AuditLogOut(BaseModel):
    id: str
    team_id: str | None
    actor_user_id: str | None
    actor: str | None  # username, also for deleted users
    action: str
    object_type: str
    object_id: str | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    created_at: datetime


class ZoneIn(BaseModel):
    name: str = Name
    description: str = ""


class ZoneUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None


class ZoneOut(OrmModel):
    id: str
    name: str
    description: str


class GitServerIn(BaseModel):
    name: str = Name
    provider: Literal["gitlab", "generic"]
    http_url: str | None = None
    ssh_url: str | None = None
    zone_id: str
    ca_bundle: str | None = None
    ssh_known_hosts: str | None = None
    default_access: Access = "hidden"


class GitServerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    provider: Literal["gitlab", "generic"] | None = None
    http_url: str | None = None
    ssh_url: str | None = None
    zone_id: str | None = None
    ca_bundle: str | None = None
    ssh_known_hosts: str | None = None
    default_access: Access | None = None


class GitServerOut(OrmModel):
    id: str
    name: str
    provider: str
    http_url: str | None
    ssh_url: str | None
    zone_id: str
    default_access: str
    has_ca_bundle: bool = False
    ssh_host_keys: list[str] = []  # "type SHA256:…" (design §8.9)


class TeamGitServerOut(BaseModel):
    """A server as a team sees it: hidden ones are left out (design §5.3)."""

    id: str
    name: str
    provider: str
    http_url: str | None
    ssh_url: str | None
    zone_id: str
    access: Access
    api_capable: bool = False  # credentials here can have API integration (ADR-0020)


class TeamAccessIn(BaseModel):
    team: str = Slug  # team slug
    access: Access


class TeamAccessOut(BaseModel):
    team_id: str
    team: str
    access: Access


class FlowPolicyIn(BaseModel):
    source_zone_id: str
    target_zone_id: str
    policy: Literal["allow", "deny"]  # approval is P1 (REQ-ZONE-02)


class FlowPolicyOut(OrmModel):
    id: str
    source_zone_id: str
    target_zone_id: str
    policy: str


class WorkerIn(BaseModel):
    name: str = Name
    zone_ids: list[str] = []
    max_concurrency: int = Field(default=4, ge=1, le=64)


class WorkerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    zone_ids: list[str] | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=64)
    status: Literal["active", "paused", "disabled"] | None = None


class WorkerTokenOut(BaseModel):
    token: str


class WorkerOut(OrmModel):
    id: str
    name: str
    zones: list[str]
    all_zones: bool
    builtin: bool
    max_concurrency: int
    status: str
    tls_verify: str | None
    last_seen_at: datetime | None
    version: str | None
    # Active and seen in the last minute, by the Server's clock (design §11.1).
    online: bool = False


class WorkerCreatedOut(BaseModel):
    worker: WorkerOut
    token: str


# ---- credentials ----------------------------------------------------------


class CredentialIn(BaseModel):
    name: str = Name
    git_server_id: str
    kind: Literal["token", "basic", "ssh_key"] = "token"
    username: str = ""
    secret: str = Field(min_length=1, max_length=20000)
    expires_at: AwareDatetime | None = None
    # Turning API integration on needs an inspection of this token (ADR-0020).
    api_enabled: bool = False
    inspection_id: str | None = None
    # Without API integration the user gives the expiry for a reminder (design §11.2).
    expiry_reminder_enabled: bool = False
    reminder_days: int = Field(default=15, ge=1, le=90)


class CredentialUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    username: str | None = None
    secret: str | None = Field(default=None, min_length=1, max_length=20000)
    expires_at: AwareDatetime | None = None
    api_enabled: bool | None = None
    inspection_id: str | None = None
    expiry_reminder_enabled: bool | None = None
    reminder_days: int | None = Field(default=None, ge=1, le=90)


class CredentialOut(OrmModel):
    """Never carries the secret (REQ-SRV-03)."""

    id: str
    name: str
    git_server_id: str
    kind: str
    username: str
    api_enabled: bool
    status: str
    last_checked_at: datetime | None
    last_error: str | None
    expires_at: datetime | None
    expiry_reminder_enabled: bool
    reminder_days: int
    created_at: datetime
    # False while the team's access to the server is below read (ADR-0019).
    usable: bool = True
    # ssh_key credentials: what to add to the git server (ADR-0022).
    ssh_public_key: str | None = None
    ssh_fingerprint: str | None = None


class InspectionIn(BaseModel):
    """Either a saved credential (connection test) or an unsaved one (design §11.1)."""

    credential_id: str | None = None
    git_server_id: str | None = None
    kind: Literal["token", "basic", "ssh_key"] = "token"
    username: str = ""
    secret: str | None = Field(default=None, min_length=1, max_length=20000)
    repo_path: str | None = Field(default=None, min_length=1, max_length=500)
    # Call the platform API: unsaved credentials default to no, saved ones to their
    # api_enabled (design §11.1).
    api: bool | None = None

    @model_validator(mode="after")
    def _one_credential(self) -> InspectionIn:
        saved = self.credential_id is not None
        unsaved = self.git_server_id is not None or self.secret is not None
        if saved == unsaved or (unsaved and (self.git_server_id is None or self.secret is None)):
            raise ValueError("give either credential_id, or git_server_id with secret")
        return self


class TokenInfoOut(BaseModel):
    name: str
    active: bool
    expires_at: date | None
    scopes: list[str]
    can_rotate: bool  # has api or self_rotate (REQ-SRV-05)


class InspectionOut(BaseModel):
    id: str
    status: Literal["pending", "running", "succeeded", "failed", "expired"]
    created_at: datetime
    expires_at: datetime
    token: TokenInfoOut | None = None
    connected: bool | None = None
    error_code: str | None = None
    error_message: str = ""
    # Whether the outcome was written onto the tested credential (design §11.1).
    credential_updated: bool = False


# ---- jobs -----------------------------------------------------------------


class RemoteIn(BaseModel):
    id: str | None = None
    name: str = Name
    role: Literal["source", "target"]
    git_server_id: str
    repo_path: str = Field(min_length=1, max_length=500)
    credential_id: str
    enabled: bool = True


class RemoteOut(OrmModel):
    id: str
    name: str
    role: str
    git_server_id: str
    repo_path: str
    credential_id: str
    enabled: bool


class RuleIn(BaseModel):
    id: str | None = None
    source_pattern: str
    target_pattern: str | None = None
    excludes: list[str] = []
    non_ff: NonFastForward = NonFastForward.REJECT
    prune: bool = False
    targets: list[str] | None = Field(default=None, description="target remote names")


class RuleOut(BaseModel):
    id: str
    position: int
    source_pattern: str
    target_pattern: str
    excludes: list[str]
    non_ff: NonFastForward
    prune: bool
    targets: list[str] | None
    target_remote_ids: list[str] | None


class JobIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    mode: Literal["mapping", "mirror"] = "mapping"
    mirror_namespaces: list[str] | None = None
    enabled: bool = True
    timeout_seconds: int = Field(default=1800, ge=30, le=86400)
    # Trigger settings (design §9.5); null turns the trigger off.
    poll_interval_seconds: int | None = Field(default=300, ge=60, le=7 * 86400)
    reconcile_interval_seconds: int | None = Field(default=86400, ge=3600, le=90 * 86400)
    remotes: list[RemoteIn]
    rules: list[RuleIn] = []


class ProbeErrorOut(BaseModel):
    code: str
    message: str


class JobOut(BaseModel):
    id: str
    name: str
    version: int
    mode: str
    mirror_namespaces: list[str]
    enabled: bool
    timeout_seconds: int
    poll_interval_seconds: int | None
    reconcile_interval_seconds: int | None
    health: str
    current_revision: int | None
    # Polling and reconcile state (design §9.5).
    next_probe_at: datetime | None
    last_probe_at: datetime | None
    probe_error: ProbeErrorOut | None
    next_reconcile_at: datetime | None
    remotes: list[RemoteOut]
    rules: list[RuleOut]
    created_at: datetime
    updated_at: datetime


class WebhookIn(BaseModel):
    enabled: bool = True


class WebhookOut(BaseModel):
    """A job's webhook (design §9.6). The secret is only ever in WebhookSecretOut."""

    provider: str
    url: str
    enabled: bool
    created_at: datetime
    last_delivery_at: datetime | None
    last_delivery_result: str | None


class WebhookSecretOut(WebhookOut):
    secret: str  # shown once: only its digest is kept


class JobSaveOut(BaseModel):
    job: JobOut
    revision_created: bool


class RevisionOut(BaseModel):
    number: int
    content_hash: str
    created_by: str | None
    created_at: datetime


class RevisionDetailOut(RevisionOut):
    snapshot: dict[str, Any]


# ---- runs -----------------------------------------------------------------


class SyncIn(BaseModel):
    refs: list[str] | None = Field(default=None, min_length=1, max_length=1000)


class BatchSyncIn(SyncIn):
    job_ids: list[str] = Field(min_length=1, max_length=200)


class SyncOut(BaseModel):
    run_id: str
    merged: bool


class BatchSyncOut(BaseModel):
    runs: list[SyncOut]


class TriggerOut(OrmModel):
    type: str
    actor_user_id: str | None
    refs: list[str] | None
    detail: str
    created_at: datetime


class RunOut(OrmModel):
    id: str
    job_id: str
    status: str
    dry_run: bool
    scope: list[str] | None
    config_revision: int | None = None
    worker_id: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error_code: str | None
    error_message: str | None
    has_changes: bool
    cancel_requested: bool
    queue_reason: QueueReason | None = None  # queued runs only (design §10.5)


class RunDetailOut(RunOut):
    triggers: list[TriggerOut]


class RefResultOut(OrmModel):
    target_remote_id: str
    rule_key: str
    source_ref: str
    source_sha: str | None
    target_ref: str
    old_sha: str | None
    new_sha: str | None
    action: str
    status: str
    reason_code: str | None
    message: str
    scanned_at: datetime


class RefStateOut(OrmModel):
    target_remote_id: str
    target_ref: str
    rule_key: str
    source_ref: str
    source_sha: str | None
    target_sha: str | None
    action: str
    status: str
    reason_code: str | None
    scanned_at: datetime
    last_run_id: str
    changed_at: datetime | None


class ChangeOut(RefResultOut):
    run_id: str
    job_id: str
    finished_at: datetime | None


# ---- notifications (design §13, ADR-0021) ---------------------------------

ChannelKind = Literal["webhook", "wecom", "dingtalk", "feishu"]
# Team and platform events; which a channel takes depends on whose it is (§13.3).
NotifyEvent = Literal[
    "run_failed",
    "run_recovered",
    "ref_force_updated",
    "ref_deleted",
    "credential_invalid",
    "credential_expiring",
    "worker_offline",
    "worker_recovered",
    "worker_incompatible",
    "no_available_worker",
]


class SubscriptionIn(BaseModel):
    job_id: str | None = None  # None: every job of the team
    events: list[NotifyEvent] = Field(min_length=1)


class SubscriptionOut(BaseModel):
    job_id: str | None
    job_name: str | None = None
    job_deleted: bool = False
    events: list[str]


class NotifyChannelIn(BaseModel):
    name: str = Name
    kind: ChannelKind
    url: str = Field(min_length=1, max_length=2000)
    secret: str | None = Field(default=None, min_length=1, max_length=200)
    enabled: bool = True
    subscriptions: list[SubscriptionIn] = Field(default_factory=list, max_length=100)


class NotifyChannelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    url: str | None = Field(default=None, min_length=1, max_length=2000)
    secret: str | None = Field(default=None, min_length=1, max_length=200)
    clear_secret: bool = False
    enabled: bool | None = None
    subscriptions: list[SubscriptionIn] | None = Field(default=None, max_length=100)


class NotifyChannelOut(BaseModel):
    """Never carries the URL or the secret: only a hint (design §13.3)."""

    id: str
    name: str
    kind: str
    url_hint: str
    has_secret: bool
    enabled: bool
    last_delivery_at: datetime | None
    last_delivery_result: str | None
    created_at: datetime
    subscriptions: list[SubscriptionOut]


class NotifyTestOut(BaseModel):
    ok: bool
    error: str = ""


class NotifySettings(BaseModel):
    """Hosts notification URLs may point to; empty means any (ADR-0021)."""

    allowed_hosts: list[str] = Field(default_factory=list, max_length=200)
