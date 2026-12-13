// Mirrors of the Server's response models (src/code_syncer/server/schemas.py).

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

export type Role = "owner" | "maintainer" | "operator" | "viewer";

export interface User {
  id: string;
  username: string;
  display_name: string;
  email: string;
  is_platform_admin: boolean;
  must_change_password: boolean;
  status: string;
}

export interface Membership {
  slug: string;
  name: string;
  role: Role;
}

export interface Me {
  user: User;
  teams: Membership[];
  csrf_token: string;
}

export interface Remote {
  id: string;
  name: string;
  role: "source" | "target";
  git_server_id: string;
  repo_path: string;
  credential_id: string;
  enabled: boolean;
}

export interface Rule {
  id: string;
  position: number;
  source_pattern: string;
  target_pattern: string;
  excludes: string[];
  non_ff: "reject" | "force" | "skip";
  prune: boolean;
  targets: string[] | null;
  target_remote_ids: string[] | null;
}

export interface Job {
  id: string;
  name: string;
  version: number;
  mode: "mapping" | "mirror";
  mirror_namespaces: string[];
  enabled: boolean;
  timeout_seconds: number;
  poll_interval_seconds: number | null;
  reconcile_interval_seconds: number | null;
  health: string;
  current_revision: number | null;
  next_probe_at: string | null;
  last_probe_at: string | null;
  probe_error: { code: string; message: string } | null;
  next_reconcile_at: string | null;
  remotes: Remote[];
  rules: Rule[];
  created_at: string;
  updated_at: string;
}

export type RunStatus = "queued" | "running" | "succeeded" | "partial" | "failed" | "canceled";

export interface Run {
  id: string;
  job_id: string;
  status: RunStatus;
  dry_run: boolean;
  scope: string[] | null;
  config_revision: number | null;
  worker_id: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error_code: string | null;
  error_message: string | null;
  has_changes: boolean;
  cancel_requested: boolean;
  queue_reason: QueueReason | null;
}

// Why a queued run waits (REQ-EXE-04, design §10.5).
export type QueueReason = "scheduled" | "job_busy" | "no_worker" | "waiting";

export interface Trigger {
  type: string;
  actor_user_id: string | null;
  refs: string[] | null;
  detail: string;
  created_at: string;
}

export interface RunDetail extends Run {
  triggers: Trigger[];
}

export interface RefResult {
  target_remote_id: string;
  rule_key: string;
  source_ref: string;
  source_sha: string | null;
  target_ref: string;
  old_sha: string | null;
  new_sha: string | null;
  action: string;
  status: string;
  reason_code: string | null;
  message: string;
  scanned_at: string;
}

export interface RefState {
  target_remote_id: string;
  target_ref: string;
  rule_key: string;
  source_ref: string;
  source_sha: string | null;
  target_sha: string | null;
  action: string;
  status: string;
  reason_code: string | null;
  scanned_at: string;
  last_run_id: string;
  changed_at: string | null;
}

export type Access = "hidden" | "visible" | "read" | "write";

export interface TeamGitServer {
  id: string;
  name: string;
  provider: "gitlab" | "generic";
  http_url: string | null;
  ssh_url: string | null;
  zone_id: string;
  access: Access;
  api_capable: boolean; // credentials here can have API integration (ADR-0020)
}

export type CredentialKind = "token" | "basic" | "ssh_key";

export interface Credential {
  id: string;
  name: string;
  git_server_id: string;
  kind: CredentialKind;
  username: string;
  api_enabled: boolean;
  status: "unknown" | "valid" | "invalid";
  last_checked_at: string | null;
  last_error: string | null;
  expires_at: string | null;
  expiry_reminder_enabled: boolean;
  reminder_days: number;
  created_at: string;
  usable: boolean;
  // SSH key credentials: what to add to the git server (ADR-0022).
  ssh_public_key: string | null;
  ssh_fingerprint: string | null;
}

export interface CredentialInput {
  name: string;
  git_server_id: string;
  kind: CredentialKind;
  username: string;
  secret: string;
  expires_at: string | null;
  // Turning API integration on needs an inspection of the token (ADR-0020).
  api_enabled?: boolean;
  inspection_id?: string;
  // A reminder of the expiry; without API integration it needs one (design §11.2).
  expiry_reminder_enabled?: boolean;
  reminder_days?: number;
}

export type CredentialUpdate = Partial<Omit<CredentialInput, "git_server_id" | "kind" | "expires_at">> & {
  expires_at?: string | null;
};

export interface InspectionInput {
  credential_id?: string;
  git_server_id?: string;
  kind?: CredentialKind;
  username?: string;
  secret?: string;
  repo_path?: string;
  api?: boolean; // call the platform API (design §11.1)
}

export interface TokenInfo {
  name: string;
  active: boolean;
  expires_at: string | null; // a date
  scopes: string[];
  can_rotate: boolean;
}

export interface Inspection {
  id: string;
  status: "pending" | "running" | "succeeded" | "failed" | "expired";
  created_at: string;
  expires_at: string;
  token: TokenInfo | null;
  connected: boolean | null;
  error_code: string | null;
  error_message: string;
  credential_updated: boolean;
}

export interface RemoteInput {
  id?: string;
  name: string;
  role: "source" | "target";
  git_server_id: string;
  repo_path: string;
  credential_id: string;
  enabled: boolean;
}

export interface RuleInput {
  id?: string;
  source_pattern: string;
  target_pattern: string | null;
  excludes: string[];
  non_ff: "reject" | "force" | "skip";
  prune: boolean;
  targets: string[] | null;
}

export interface JobInput {
  name: string;
  mode: "mapping" | "mirror";
  mirror_namespaces: string[] | null;
  enabled: boolean;
  timeout_seconds: number;
  poll_interval_seconds: number | null;
  reconcile_interval_seconds: number | null;
  remotes: RemoteInput[];
  rules: RuleInput[];
}

export interface JobSave {
  job: Job;
  revision_created: boolean;
}

export interface Webhook {
  provider: string;
  url: string;
  enabled: boolean;
  created_at: string;
  last_delivery_at: string | null;
  last_delivery_result: string | null;
}

export interface WebhookSecret extends Webhook {
  secret: string;
}

export interface Revision {
  number: number;
  content_hash: string;
  created_by: string | null;
  created_at: string;
}

export interface RevisionDetail extends Revision {
  snapshot: Record<string, unknown>;
}

export interface SyncResult {
  run_id: string;
  merged: boolean;
}

export interface Member {
  user_id: string;
  username: string;
  role: Role;
}

export interface AuditLog {
  id: string;
  team_id: string | null;
  actor_user_id: string | null;
  actor: string | null;
  action: string;
  object_type: string;
  object_id: string | null;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  created_at: string;
}

// Notifications (REQ-NTF-01, design §13).
export type ChannelKind = "webhook" | "wecom" | "dingtalk" | "feishu";
export type TeamEvent =
  | "run_failed"
  | "run_recovered"
  | "ref_force_updated"
  | "ref_deleted"
  | "credential_invalid"
  | "credential_expiring";
// Events of the platform, for platform channels only (design §10.5, §13.3).
export type PlatformEvent = "worker_offline" | "worker_recovered" | "worker_incompatible" | "no_available_worker";
export type NotifyEvent = TeamEvent | PlatformEvent;

export interface SubscriptionInput {
  job_id: string | null; // null: every job of the team (always, on a platform channel)
  events: NotifyEvent[];
}

export interface Subscription extends SubscriptionInput {
  job_name: string | null;
  job_deleted: boolean;
}

// Never carries the URL or the secret: only a hint (design §13.3).
export interface NotifyChannel {
  id: string;
  name: string;
  kind: ChannelKind;
  url_hint: string;
  has_secret: boolean;
  enabled: boolean;
  last_delivery_at: string | null;
  last_delivery_result: string | null;
  created_at: string;
  subscriptions: Subscription[];
}

export interface NotifyChannelInput {
  name: string;
  kind: ChannelKind;
  url: string;
  secret?: string;
  enabled: boolean;
  subscriptions: SubscriptionInput[];
}

export interface NotifyChannelUpdate {
  name?: string;
  url?: string;
  secret?: string;
  clear_secret?: boolean;
  enabled?: boolean;
  subscriptions?: SubscriptionInput[];
}

export interface NotifyTest {
  ok: boolean;
  error: string;
}
