import { describe, expect, it } from "vitest";

import type { TeamGitServer } from "@/api/types";
import { expiryFromDate, needsInspection, secretTooShort, suggestedScopes } from "@/credentials";

const server = (provider: "gitlab" | "generic"): TeamGitServer => ({
  id: "s",
  name: "s",
  provider,
  http_url: "https://git.example",
  ssh_url: null,
  zone_id: "z",
  access: "write",
});

describe("credential form rules", () => {
  it("counts bytes, not characters (UX-CRED-03)", () => {
    expect(secretTooShort("glpat-12345")).toBe(true); // 11 bytes
    expect(secretTooShort("glpat-123456")).toBe(false);
    expect(secretTooShort("令牌令牌")).toBe(false); // 12 bytes in UTF-8
  });

  it("inspects GitLab tokens only (UX-CRED-04)", () => {
    expect(needsInspection(server("gitlab"), "token")).toBe(true);
    expect(needsInspection(server("gitlab"), "basic")).toBe(false);
    expect(needsInspection(server("generic"), "token")).toBe(false);
    expect(needsInspection(undefined, "token")).toBe(false);
  });

  it("suggests scopes by access level (UX-CRED-06)", () => {
    expect(suggestedScopes("write")).toEqual(["write_repository", "self_rotate"]);
    expect(suggestedScopes("read")).toEqual(["read_repository", "self_rotate"]);
    expect(suggestedScopes("visible")).toEqual([]);
  });

  it("turns a token's expiry date into a time", () => {
    expect(expiryFromDate("2027-01-31")).toBe("2027-01-31T00:00:00Z");
    expect(expiryFromDate(null)).toBeNull();
  });
});
