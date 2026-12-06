import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Me } from "@/api/types";
import { useSession } from "@/stores/session";

vi.mock("@/api/endpoints", () => ({
  api: { me: vi.fn(), login: vi.fn(), logout: vi.fn(), changePassword: vi.fn() },
}));

function me(overrides: Partial<Me["user"]> = {}, teams = ["alpha", "beta"]): Me {
  return {
    user: {
      id: "u1",
      username: "ada",
      display_name: "",
      email: "",
      is_platform_admin: false,
      must_change_password: false,
      status: "active",
      ...overrides,
    },
    teams: teams.map((slug) => ({ slug, name: slug.toUpperCase(), role: "viewer" })),
    csrf_token: "csrf",
  };
}

describe("session store", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    localStorage.clear();
    vi.mocked(api.me).mockReset();
  });

  it("starts with the first team and remembers the one chosen", async () => {
    vi.mocked(api.me).mockResolvedValue(me());
    const session = useSession();
    expect(await session.load()).toBe(true);
    expect(session.team?.slug).toBe("alpha");
    session.selectTeam("beta");
    expect(localStorage.getItem("code-syncer.team")).toBe("beta");

    setActivePinia(createPinia());
    const again = useSession();
    await again.load();
    expect(again.team?.slug).toBe("beta");
  });

  it("forgets a remembered team the user has left", async () => {
    localStorage.setItem("code-syncer.team", "gone");
    vi.mocked(api.me).mockResolvedValue(me());
    const session = useSession();
    await session.load();
    expect(session.team?.slug).toBe("alpha");
  });

  it("knows when nobody is logged in", async () => {
    vi.mocked(api.me).mockRejectedValue(new ApiError(401, "UNAUTHENTICATED", ""));
    const session = useSession();
    expect(await session.load()).toBe(false);
    expect(session.loaded).toBe(true);
  });

  it("holds a user who must change the password at that step", async () => {
    vi.mocked(api.me).mockRejectedValue(new ApiError(403, "PASSWORD_CHANGE_REQUIRED", ""));
    const session = useSession();
    expect(await session.load()).toBe(true);
    expect(session.mustChangePassword).toBe(true);
    expect(session.me).toBeNull();

    vi.mocked(api.login).mockResolvedValue(me({ must_change_password: true }));
    await session.login("ada", "pw");
    expect(session.mustChangePassword).toBe(true);
    expect(session.me).toBeNull();
  });

  it("passes other failures on", async () => {
    vi.mocked(api.me).mockRejectedValue(new ApiError(0, "NETWORK_UNAVAILABLE", ""));
    await expect(useSession().load()).rejects.toMatchObject({ code: "NETWORK_UNAVAILABLE" });
  });

  it("keeps the session when a later read cannot reach the Server", async () => {
    vi.mocked(api.me).mockResolvedValue(me());
    const session = useSession();
    await session.load();
    vi.mocked(api.me).mockRejectedValue(new ApiError(0, "NETWORK_UNAVAILABLE", ""));
    await expect(session.load()).rejects.toMatchObject({ code: "NETWORK_UNAVAILABLE" });
    expect(session.loggedIn).toBe(true);
  });
});
