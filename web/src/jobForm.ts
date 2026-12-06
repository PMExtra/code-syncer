// The job editor's working copy, and its conversion to and from the API (design §9.5, §7).
import type { Job, JobInput, RuleInput } from "@/api/types";

export const DEFAULT_MIRROR_NAMESPACES = ["refs/heads/", "refs/tags/"];
// The Server's defaults and bounds (JobIn).
export const POLL_MINUTES = { default: 5, min: 1, max: 7 * 24 * 60 };
export const RECONCILE_HOURS = { default: 24, min: 1, max: 90 * 24 };
export const TIMEOUT_MINUTES = { default: 30, min: 1, max: 24 * 60 };

export interface RemoteDraft {
  key: string; // stable while editing, also for remotes not saved yet
  id?: string;
  name: string;
  role: "source" | "target";
  git_server_id: string;
  repo_path: string;
  credential_id: string;
  enabled: boolean;
}

export interface RuleDraft {
  key: string;
  id?: string;
  source_pattern: string;
  target_pattern: string; // "" keeps the source name
  excludes: string[];
  non_ff: RuleInput["non_ff"];
  prune: boolean;
  targets: string[]; // remote keys; none means every target
}

export interface JobDraft {
  name: string;
  mode: "mapping" | "mirror";
  mirror_namespaces: string[];
  enabled: boolean;
  timeoutMinutes: number;
  pollMinutes: number | null; // null: off
  reconcileHours: number | null;
  remotes: RemoteDraft[];
  rules: RuleDraft[];
  // The saved values in seconds, kept for fields shown rounded and left untouched.
  saved?: { timeout: number; poll: number | null; reconcile: number | null };
}

/** Seconds for a field shown in larger units: the saved value while the field is unchanged. */
function seconds(value: number | null, unit: number, saved: number | null | undefined): number | null {
  if (value === null) return null;
  if (saved != null && Math.round(saved / unit) === value) return saved;
  return value * unit;
}

let counter = 0;
export function newKey(): string {
  counter += 1;
  return `new-${counter}`;
}

export function newRemote(role: "source" | "target"): RemoteDraft {
  return { key: newKey(), name: "", role, git_server_id: "", repo_path: "", credential_id: "", enabled: true };
}

export function newRule(): RuleDraft {
  return {
    key: newKey(),
    source_pattern: "",
    target_pattern: "",
    excludes: [],
    non_ff: "reject",
    prune: false,
    targets: [],
  };
}

export function emptyDraft(): JobDraft {
  return {
    name: "",
    mode: "mapping",
    mirror_namespaces: [...DEFAULT_MIRROR_NAMESPACES],
    enabled: true,
    timeoutMinutes: TIMEOUT_MINUTES.default,
    pollMinutes: POLL_MINUTES.default,
    reconcileHours: RECONCILE_HOURS.default,
    remotes: [newRemote("source"), newRemote("target")],
    rules: [{ ...newRule(), source_pattern: "refs/heads/*" }],
  };
}

export function draftFromJob(job: Job): JobDraft {
  return {
    name: job.name,
    mode: job.mode,
    mirror_namespaces: job.mode === "mirror" ? [...job.mirror_namespaces] : [...DEFAULT_MIRROR_NAMESPACES],
    enabled: job.enabled,
    saved: {
      timeout: job.timeout_seconds,
      poll: job.poll_interval_seconds,
      reconcile: job.reconcile_interval_seconds,
    },
    timeoutMinutes: Math.max(1, Math.round(job.timeout_seconds / 60)),
    pollMinutes: job.poll_interval_seconds === null ? null : Math.round(job.poll_interval_seconds / 60),
    reconcileHours:
      job.reconcile_interval_seconds === null ? null : Math.round(job.reconcile_interval_seconds / 3600),
    remotes: job.remotes.map((r) => ({ ...r, key: r.id })),
    rules: job.rules.map((r) => ({
      key: r.id,
      id: r.id,
      source_pattern: r.source_pattern,
      target_pattern: r.target_pattern === r.source_pattern ? "" : r.target_pattern,
      excludes: [...r.excludes],
      non_ff: r.non_ff,
      prune: r.prune,
      targets: r.target_remote_ids ?? [],
    })),
  };
}

function targetNames(draft: JobDraft): Record<string, string> {
  return Object.fromEntries(
    draft.remotes.filter((r) => r.role === "target").map((r) => [r.key, r.name.trim()]),
  );
}

/**
 * Rules whose chosen targets have all left the job. Saved as they are, they would
 * apply to every target, so the editor asks for a choice instead.
 */
export function orphanedRules(draft: JobDraft): RuleDraft[] {
  if (draft.mode === "mirror") return [];
  const names = targetNames(draft);
  return draft.rules.filter((r) => r.targets.length > 0 && !r.targets.some((k) => names[k]));
}

export function toInput(draft: JobDraft): JobInput {
  const names = targetNames(draft);
  const mirror = draft.mode === "mirror";
  return {
    name: draft.name.trim(),
    mode: draft.mode,
    mirror_namespaces: mirror ? draft.mirror_namespaces : null,
    enabled: draft.enabled,
    timeout_seconds: seconds(draft.timeoutMinutes, 60, draft.saved?.timeout) ?? draft.timeoutMinutes * 60,
    poll_interval_seconds: seconds(draft.pollMinutes, 60, draft.saved?.poll),
    reconcile_interval_seconds: seconds(draft.reconcileHours, 3600, draft.saved?.reconcile),
    remotes: draft.remotes.map((r) => ({
      ...(r.id ? { id: r.id } : {}),
      name: r.name.trim(),
      role: r.role,
      git_server_id: r.git_server_id,
      repo_path: r.repo_path.trim(),
      credential_id: r.credential_id,
      enabled: r.enabled,
    })),
    rules: mirror
      ? []
      : draft.rules.map((r) => {
          // Targets removed from the job meanwhile drop out (see orphanedRules).
          const targets = r.targets.map((k) => names[k]).filter((n): n is string => Boolean(n));
          return {
            ...(r.id ? { id: r.id } : {}),
            source_pattern: r.source_pattern.trim(),
            target_pattern: r.target_pattern.trim() || null,
            excludes: r.excludes,
            non_ff: r.non_ff,
            prune: r.prune,
            targets: targets.length ? targets : null,
          };
        }),
  };
}
