// The platform administration API (design §5.1, §15.1).
import { request, withQuery } from "./client";
import type {
  Access,
  AuditLog,
  Member,
  NotifyChannel,
  NotifyChannelInput,
  NotifyChannelUpdate,
  NotifyTest,
  Page,
  QueueReason,
  Role,
  RunStatus,
  User,
} from "./types";
import type { AuditQuery } from "./endpoints";

export interface Team {
  id: string;
  slug: string;
  name: string;
  status: string;
  created_at: string;
}

export interface UserInput {
  username: string;
  display_name: string;
  email: string;
  is_platform_admin: boolean;
}

export interface UserUpdate {
  display_name?: string;
  email?: string;
  is_platform_admin?: boolean;
  status?: "active" | "disabled";
}

export interface Zone {
  id: string;
  name: string;
  description: string;
}

export interface GitServer {
  id: string;
  name: string;
  provider: "gitlab" | "generic";
  http_url: string | null;
  ssh_url: string | null;
  zone_id: string;
  default_access: Access;
  has_ca_bundle: boolean;
  ssh_host_keys: string[]; // "type SHA256:…" (design §8.9)
}

export interface GitServerInput {
  name: string;
  provider: "gitlab" | "generic";
  http_url: string | null;
  ssh_url: string | null;
  zone_id: string;
  ca_bundle?: string | null;
  ssh_known_hosts?: string | null;
  default_access: Access;
}

export interface TeamAccess {
  team_id: string;
  team: string;
  access: Access;
}

export interface FlowPolicy {
  id: string;
  source_zone_id: string;
  target_zone_id: string;
  policy: "allow" | "deny";
}

export interface Worker {
  id: string;
  name: string;
  zones: string[];
  all_zones: boolean;
  builtin: boolean;
  max_concurrency: number;
  status: "active" | "paused" | "disabled";
  tls_verify: string | null;
  last_seen_at: string | null;
  version: string | null;
  /** Active and seen in the last minute, by the Server's clock (design §11.1). */
  online: boolean;
}

export interface WorkerInput {
  name?: string;
  zone_ids?: string[];
  max_concurrency?: number;
  status?: Worker["status"];
}

export interface AdminRun {
  id: string;
  team_id: string;
  team: string;
  team_deleted: boolean;
  job_id: string;
  job_name: string;
  status: RunStatus;
  error_code: string | null;
  error_message: string | null;
  worker: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  queue_reason: QueueReason | null;
}

export interface AdminAuditQuery extends AuditQuery {
  team_id?: string;
  platform_only?: string;
}

// Hosts notification URLs may point to; empty means any (ADR-0021).
export interface NotifySettings {
  allowed_hosts: string[];
}

const A = "/admin";

export const admin = {
  users: () => request<Page<User>>("GET", `${A}/users`),
  createUser: (body: UserInput) =>
    request<{ user: User; initial_password: string }>("POST", `${A}/users`, body),
  updateUser: (id: string, body: UserUpdate) => request<User>("PATCH", `${A}/users/${id}`, body),
  resetPassword: (id: string) => request<{ password: string }>("POST", `${A}/users/${id}/password`),
  deleteUser: (id: string) => request<void>("DELETE", `${A}/users/${id}`),

  teams: () => request<Page<Team>>("GET", `${A}/teams`),
  createTeam: (slug: string, name: string) => request<Team>("POST", `${A}/teams`, { slug, name }),
  renameTeam: (slug: string, name: string) => request<Team>("PATCH", `${A}/teams/${slug}`, { name }),
  deleteTeam: (slug: string) => request<void>("DELETE", `${A}/teams/${slug}`),
  members: (slug: string) => request<Page<Member>>("GET", `${A}/teams/${slug}/members`),
  setMember: (slug: string, username: string, role: Role) =>
    request<Member>("PUT", `${A}/teams/${slug}/members`, { username, role }),
  removeMember: (slug: string, userId: string) =>
    request<void>("DELETE", `${A}/teams/${slug}/members/${userId}`),

  zones: () => request<Page<Zone>>("GET", `${A}/zones`),
  createZone: (name: string, description: string) =>
    request<Zone>("POST", `${A}/zones`, { name, description }),
  updateZone: (id: string, name: string, description: string) =>
    request<Zone>("PATCH", `${A}/zones/${id}`, { name, description }),
  deleteZone: (id: string) => request<void>("DELETE", `${A}/zones/${id}`),
  flowPolicies: () => request<Page<FlowPolicy>>("GET", `${A}/zone-flow-policies`),
  setFlowPolicy: (source_zone_id: string, target_zone_id: string, policy: "allow" | "deny") =>
    request<FlowPolicy>("PUT", `${A}/zone-flow-policies`, { source_zone_id, target_zone_id, policy }),
  removeFlowPolicy: (id: string) => request<void>("DELETE", `${A}/zone-flow-policies/${id}`),

  gitServers: () => request<Page<GitServer>>("GET", `${A}/git-servers`),
  createGitServer: (body: GitServerInput) => request<GitServer>("POST", `${A}/git-servers`, body),
  updateGitServer: (id: string, body: Partial<GitServerInput>) =>
    request<GitServer>("PATCH", `${A}/git-servers/${id}`, body),
  deleteGitServer: (id: string) => request<void>("DELETE", `${A}/git-servers/${id}`),
  teamAccess: (id: string) => request<Page<TeamAccess>>("GET", `${A}/git-servers/${id}/team-access`),
  setTeamAccess: (id: string, team: string, access: Access) =>
    request<TeamAccess>("PUT", `${A}/git-servers/${id}/team-access`, { team, access }),
  removeTeamAccess: (id: string, teamId: string) =>
    request<void>("DELETE", `${A}/git-servers/${id}/team-access/${teamId}`),

  workers: () => request<Page<Worker>>("GET", `${A}/workers`),
  createWorker: (body: Required<Pick<WorkerInput, "name" | "zone_ids" | "max_concurrency">>) =>
    request<{ worker: Worker; token: string }>("POST", `${A}/workers`, body),
  updateWorker: (id: string, body: WorkerInput) => request<Worker>("PATCH", `${A}/workers/${id}`, body),
  rotateWorkerToken: (id: string) => request<{ token: string }>("POST", `${A}/workers/${id}/token`),
  deleteWorker: (id: string) => request<void>("DELETE", `${A}/workers/${id}`),

  runs: (query: { team_id?: string; status?: string; cursor?: string | null }) =>
    request<Page<AdminRun>>("GET", withQuery(`${A}/runs`, query)),
  notifySettings: () => request<NotifySettings>("GET", `${A}/notify-settings`),
  saveNotifySettings: (body: NotifySettings) => request<NotifySettings>("PUT", `${A}/notify-settings`, body),
  // Platform channels take platform events (design §13.3).
  notifyChannels: () => request<Page<NotifyChannel>>("GET", `${A}/notify-channels`),
  createNotifyChannel: (body: NotifyChannelInput) => request<NotifyChannel>("POST", `${A}/notify-channels`, body),
  updateNotifyChannel: (id: string, body: NotifyChannelUpdate) =>
    request<NotifyChannel>("PATCH", `${A}/notify-channels/${id}`, body),
  deleteNotifyChannel: (id: string) => request<void>("DELETE", `${A}/notify-channels/${id}`),
  testNotifyChannel: (id: string) => request<NotifyTest>("POST", `${A}/notify-channels/${id}/test`),
  auditLogs: (query: AdminAuditQuery) =>
    request<Page<AuditLog>>("GET", withQuery(`${A}/audit-logs`, { ...query })),
};
