import { describe, expect, it } from "vitest";

import type { Job } from "@/api/types";
import { draftFromJob, emptyDraft, orphanedRules, toInput } from "@/jobForm";

const job: Job = {
  id: "j1",
  name: "app",
  version: 3,
  mode: "mapping",
  mirror_namespaces: [],
  enabled: true,
  timeout_seconds: 1800,
  poll_interval_seconds: null,
  reconcile_interval_seconds: 86400,
  health: "healthy",
  current_revision: 2,
  next_probe_at: null,
  last_probe_at: null,
  probe_error: null,
  next_reconcile_at: null,
  remotes: [
    { id: "r1", name: "origin", role: "source", git_server_id: "s1", repo_path: "g/app", credential_id: "c1", enabled: true },
    { id: "r2", name: "backup", role: "target", git_server_id: "s2", repo_path: "g/app", credential_id: "c2", enabled: true },
  ],
  rules: [
    {
      id: "u1",
      position: 0,
      source_pattern: "refs/heads/*",
      target_pattern: "refs/heads/*",
      excludes: ["refs/heads/tmp/*"],
      non_ff: "reject",
      prune: true,
      targets: ["backup"],
      target_remote_ids: ["r2"],
    },
  ],
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z",
};

describe("job editor conversion (REQ-RULE-01, design §9.5)", () => {
  it("round-trips a saved job", () => {
    const input = toInput(draftFromJob(job));
    expect(input).toMatchObject({
      name: "app",
      mode: "mapping",
      mirror_namespaces: null,
      timeout_seconds: 1800,
      poll_interval_seconds: null,
      reconcile_interval_seconds: 86400,
    });
    expect(input.remotes.map((r) => r.id)).toEqual(["r1", "r2"]);
    expect(input.rules[0]).toEqual({
      id: "u1",
      source_pattern: "refs/heads/*",
      target_pattern: null,
      excludes: ["refs/heads/tmp/*"],
      non_ff: "reject",
      prune: true,
      targets: ["backup"],
    });
  });

  it("keeps odd saved intervals that the user did not touch", () => {
    const odd = { ...job, timeout_seconds: 45, poll_interval_seconds: 90, reconcile_interval_seconds: 5400 };
    const draft = draftFromJob(odd);
    draft.name = "renamed";
    expect(toInput(draft)).toMatchObject({
      timeout_seconds: 45,
      poll_interval_seconds: 90,
      reconcile_interval_seconds: 5400,
    });
    draft.pollMinutes = 3;
    expect(toInput(draft).poll_interval_seconds).toBe(180);
  });

  it("follows a renamed target", () => {
    const draft = draftFromJob(job);
    draft.remotes[1]!.name = "archive";
    expect(toInput(draft).rules[0]?.targets).toEqual(["archive"]);
    expect(orphanedRules(draft)).toEqual([]);
  });

  it("flags a rule whose only target left, instead of widening it to all", () => {
    const draft = draftFromJob(job);
    draft.remotes[1]!.role = "source";
    expect(orphanedRules(draft).map((r) => r.id)).toEqual(["u1"]);
    draft.remotes.splice(1, 1);
    expect(orphanedRules(draft).map((r) => r.id)).toEqual(["u1"]);
  });

  it("sends no rules in mirror mode and keeps the namespaces", () => {
    const draft = emptyDraft();
    draft.mode = "mirror";
    const input = toInput(draft);
    expect(input.rules).toEqual([]);
    expect(input.mirror_namespaces).toEqual(["refs/heads/", "refs/tags/"]);
    expect(input.poll_interval_seconds).toBe(300);
  });
});
