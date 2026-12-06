import { describe, expect, it } from "vitest";

import { lineDiff, snapshotLines, withContext } from "@/diff";

describe("lineDiff", () => {
  it("marks added and removed lines around common ones", () => {
    const ops = lineDiff(["a", "b", "c", "d"], ["a", "c", "x", "d"]);
    expect(ops).toEqual([
      { kind: "same", text: "a" },
      { kind: "removed", text: "b" },
      { kind: "same", text: "c" },
      { kind: "added", text: "x" },
      { kind: "same", text: "d" },
    ]);
  });

  it("handles empty sides", () => {
    expect(lineDiff([], ["a"])).toEqual([{ kind: "added", text: "a" }]);
    expect(lineDiff(["a"], [])).toEqual([{ kind: "removed", text: "a" }]);
    expect(lineDiff(["a"], ["a"])).toEqual([{ kind: "same", text: "a" }]);
  });
});

describe("snapshotLines", () => {
  it("shows names instead of ids and drops internal ids (REQ-AUD-05)", () => {
    const lines = snapshotLines(
      {
        mode: "mapping",
        remotes: [
          { id: "r1", name: "origin", git_server_id: "s1", credential_id: "c1", role: "source" },
          { id: "r2", name: "mirror", git_server_id: "s2", credential_id: "gone", role: "target" },
        ],
        rules: [{ id: "u1", source_pattern: "refs/heads/*", target_remote_ids: ["r2"] }],
      },
      { servers: { s1: "gitlab-a", s2: "gitlab-b" }, credentials: { c1: "bot" } },
    ).join("\n");
    expect(lines).toContain('"git_server": "gitlab-a"');
    expect(lines).toContain('"credential": "bot"');
    expect(lines).toContain('"credential": "gone"'); // a deleted credential shows its id
    expect(lines).toContain('"mirror"');
    expect(lines).not.toContain('"id"');
    expect(lines).not.toContain("r2");
  });
});

describe("withContext", () => {
  it("folds unchanged lines far from a change", () => {
    const before = ["1", "2", "3", "4", "5", "6", "7", "8"];
    const after = ["1", "2", "3", "4", "5", "6", "7", "X"];
    const rows = withContext(lineDiff(before, after), 2);
    expect(rows[0]).toEqual({ kind: "gap", count: 5 });
    expect(rows.slice(1).map((r) => r.kind)).toEqual(["same", "same", "removed", "added"]);
  });

  it("folds everything when nothing changed", () => {
    expect(withContext(lineDiff(["a", "b"], ["a", "b"]))).toEqual([{ kind: "gap", count: 2 }]);
  });
});
