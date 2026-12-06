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
  non_ff: string;
  prune: boolean;
  targets: string[] | null;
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
}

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
