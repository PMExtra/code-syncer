import { request, withQuery } from "./client";
import type {
  AuditLog,
  Credential,
  CredentialInput,
  CredentialUpdate,
  Inspection,
  InspectionInput,
  Job,
  JobInput,
  JobSave,
  Me,
  Member,
  NotifyChannel,
  NotifyChannelInput,
  NotifyChannelUpdate,
  NotifyTest,
  Page,
  RefResult,
  RefState,
  Revision,
  RevisionDetail,
  Role,
  Run,
  RunDetail,
  SyncResult,
  TeamGitServer,
  Webhook,
  WebhookSecret,
} from "./types";

const team = (slug: string) => `/teams/${encodeURIComponent(slug)}`;

export interface AuditQuery {
  action?: string;
  object_type?: string;
  object_id?: string;
  since?: string;
  until?: string;
  cursor?: string | null;
}

export const api = {
  login: (username: string, password: string) =>
    request<Me>("POST", "/auth/login", { username, password }, { quietUnauthenticated: true }),
  logout: () => request<void>("POST", "/auth/logout"),
  me: () => request<Me>("GET", "/me", undefined, { quietUnauthenticated: true }),
  changePassword: (oldPassword: string, newPassword: string) =>
    request<void>("POST", "/auth/password", {
      old_password: oldPassword,
      new_password: newPassword,
    }),

  jobs: (slug: string) => request<Page<Job>>("GET", `${team(slug)}/jobs`),
  job: (slug: string, jobId: string) => request<Job>("GET", `${team(slug)}/jobs/${jobId}`),
  createJob: (slug: string, body: JobInput) => request<JobSave>("POST", `${team(slug)}/jobs`, body),
  updateJob: (slug: string, jobId: string, body: JobInput, version: number) =>
    request<JobSave>("PUT", `${team(slug)}/jobs/${jobId}`, body, { ifMatch: version }),
  deleteJob: (slug: string, jobId: string, version: number) =>
    request<void>("DELETE", `${team(slug)}/jobs/${jobId}`, undefined, { ifMatch: version }),
  syncJob: (slug: string, jobId: string, refs: string[] | null) =>
    request<SyncResult>("POST", `${team(slug)}/jobs/${jobId}/sync`, { refs }),
  refStates: (slug: string, jobId: string, query: { status?: string; cursor?: string | null }) =>
    request<Page<RefState>>("GET", withQuery(`${team(slug)}/jobs/${jobId}/refs`, query)),
  revisions: (slug: string, jobId: string) =>
    request<Page<Revision>>("GET", `${team(slug)}/jobs/${jobId}/revisions`),
  revision: (slug: string, jobId: string, number: number) =>
    request<RevisionDetail>("GET", `${team(slug)}/jobs/${jobId}/revisions/${number}`),

  webhook: (slug: string, jobId: string) => request<Webhook>("GET", `${team(slug)}/jobs/${jobId}/webhook`),
  saveWebhook: (slug: string, jobId: string, enabled: boolean) =>
    request<Webhook | WebhookSecret>("PUT", `${team(slug)}/jobs/${jobId}/webhook`, { enabled }),
  rotateWebhookSecret: (slug: string, jobId: string) =>
    request<WebhookSecret>("POST", `${team(slug)}/jobs/${jobId}/webhook/secret`),
  deleteWebhook: (slug: string, jobId: string) =>
    request<void>("DELETE", `${team(slug)}/jobs/${jobId}/webhook`),

  runs: (slug: string, query: { job_id?: string; cursor?: string | null; limit?: number }) =>
    request<Page<Run>>("GET", withQuery(`${team(slug)}/runs`, query)),
  run: (slug: string, runId: string) => request<RunDetail>("GET", `${team(slug)}/runs/${runId}`),
  runResults: (slug: string, runId: string, cursor?: string | null) =>
    request<Page<RefResult>>("GET", withQuery(`${team(slug)}/runs/${runId}/results`, { cursor })),
  runLog: (slug: string, runId: string) =>
    request<string>("GET", `${team(slug)}/runs/${runId}/log`, undefined, { text: true }),
  cancelRun: (slug: string, runId: string) => request<Run>("POST", `${team(slug)}/runs/${runId}/cancel`),

  gitServers: (slug: string) => request<Page<TeamGitServer>>("GET", `${team(slug)}/git-servers`),
  credentials: (slug: string) => request<Page<Credential>>("GET", `${team(slug)}/credentials`),
  createCredential: (slug: string, body: CredentialInput) =>
    request<Credential>("POST", `${team(slug)}/credentials`, body),
  updateCredential: (slug: string, id: string, body: CredentialUpdate) =>
    request<Credential>("PATCH", `${team(slug)}/credentials/${id}`, body),
  deleteCredential: (slug: string, id: string) =>
    request<void>("DELETE", `${team(slug)}/credentials/${id}`),
  inspect: (slug: string, body: InspectionInput) =>
    request<Inspection>("POST", `${team(slug)}/credential-inspections`, body),
  inspection: (slug: string, id: string) =>
    request<Inspection>("GET", `${team(slug)}/credential-inspections/${id}`),

  notifyChannels: (slug: string) => request<Page<NotifyChannel>>("GET", `${team(slug)}/notify-channels`),
  createNotifyChannel: (slug: string, body: NotifyChannelInput) =>
    request<NotifyChannel>("POST", `${team(slug)}/notify-channels`, body),
  updateNotifyChannel: (slug: string, id: string, body: NotifyChannelUpdate) =>
    request<NotifyChannel>("PATCH", `${team(slug)}/notify-channels/${id}`, body),
  deleteNotifyChannel: (slug: string, id: string) =>
    request<void>("DELETE", `${team(slug)}/notify-channels/${id}`),
  testNotifyChannel: (slug: string, id: string) =>
    request<NotifyTest>("POST", `${team(slug)}/notify-channels/${id}/test`),

  members: (slug: string) => request<Page<Member>>("GET", `${team(slug)}/members`),
  setMember: (slug: string, username: string, role: Role) =>
    request<Member>("PUT", `${team(slug)}/members`, { username, role }),
  removeMember: (slug: string, userId: string) =>
    request<void>("DELETE", `${team(slug)}/members/${userId}`),

  auditLogs: (slug: string, query: AuditQuery) =>
    request<Page<AuditLog>>("GET", withQuery(`${team(slug)}/audit-logs`, { ...query })),
};
