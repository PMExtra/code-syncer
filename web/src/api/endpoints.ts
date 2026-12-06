import { request, withQuery } from "./client";
import type { Job, Me, Page, RefResult, RefState, Run, RunDetail } from "./types";

const team = (slug: string) => `/teams/${encodeURIComponent(slug)}`;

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
  refStates: (slug: string, jobId: string, query: { status?: string; cursor?: string | null }) =>
    request<Page<RefState>>("GET", withQuery(`${team(slug)}/jobs/${jobId}/refs`, query)),

  runs: (slug: string, query: { job_id?: string; cursor?: string | null; limit?: number }) =>
    request<Page<Run>>("GET", withQuery(`${team(slug)}/runs`, query)),
  run: (slug: string, runId: string) => request<RunDetail>("GET", `${team(slug)}/runs/${runId}`),
  runResults: (slug: string, runId: string, cursor?: string | null) =>
    request<Page<RefResult>>("GET", withQuery(`${team(slug)}/runs/${runId}/results`, { cursor })),
  runLog: (slug: string, runId: string) =>
    request<string>("GET", `${team(slug)}/runs/${runId}/log`, undefined, { text: true }),
};
