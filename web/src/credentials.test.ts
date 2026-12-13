import { describe, expect, it } from "vitest";

import type { TeamGitServer } from "@/api/types";
import { apiCapable, expiryFromDate, kindAvailable, secretTooShort, suggestedScopes } from "@/credentials";

const server = (provider: "gitlab" | "generic"): TeamGitServer => ({
  id: "s",
  name: "s",
  provider,
  http_url: "https://git.example",
  ssh_url: null,
  zone_id: "z",
  access: "write",
  api_capable: provider === "gitlab",
});

describe("credential form rules", () => {
  it("counts bytes, not characters (UX-CRED-03)", () => {
    expect(secretTooShort("glpat-12345")).toBe(true); // 11 bytes
    expect(secretTooShort("glpat-123456")).toBe(false);
    expect(secretTooShort("令牌令牌")).toBe(false); // 12 bytes in UTF-8
  });

  it("offers each kind only where the server has its address (ADR-0022)", () => {
    const httpOnly = server("gitlab");
    const sshOnly = { ...server("generic"), http_url: null, ssh_url: "ssh://git@h" };
    expect(kindAvailable(httpOnly, "token")).toBe(true);
    expect(kindAvailable(httpOnly, "ssh_key")).toBe(false);
    expect(kindAvailable(sshOnly, "ssh_key")).toBe(true);
    expect(kindAvailable(sshOnly, "basic")).toBe(false);
    expect(kindAvailable(undefined, "ssh_key")).toBe(true); // no server chosen yet
  });

  it("offers API integration for tokens on servers with an API (ADR-0020)", () => {
    expect(apiCapable(server("gitlab"), "token")).toBe(true);
    expect(apiCapable(server("gitlab"), "basic")).toBe(false);
    expect(apiCapable(server("generic"), "token")).toBe(false);
    expect(apiCapable(undefined, "token")).toBe(false);
  });

  it("suggests scopes by access level, or the full API (UX-CRED-06, ADR-0020)", () => {
    expect(suggestedScopes("write", false)).toEqual(["write_repository"]);
    expect(suggestedScopes("read", false)).toEqual(["read_repository"]);
    expect(suggestedScopes("visible", false)).toEqual([]);
    expect(suggestedScopes("read", true)).toEqual(["api"]);
  });

  it("turns a token's expiry date into a time", () => {
    expect(expiryFromDate("2027-01-31")).toBe("2027-01-31T00:00:00Z");
    expect(expiryFromDate(null)).toBeNull();
  });
});
