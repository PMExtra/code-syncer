import { defineStore } from "pinia";
import { computed, ref } from "vue";

import { ApiError, setCsrfToken } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Me, Membership, Role } from "@/api/types";
import { atLeast } from "@/roles";

const TEAM_KEY = "code-syncer.team";

/** Who is logged in, and which team they are looking at. */
export const useSession = defineStore("session", () => {
  const me = ref<Me | null>(null);
  const loaded = ref(false);
  const mustChangePassword = ref(false);
  const teamSlug = ref<string | null>(localStorage.getItem(TEAM_KEY));

  const loggedIn = computed(() => me.value !== null || mustChangePassword.value);
  const teams = computed<Membership[]>(() => me.value?.teams ?? []);
  const team = computed(() => teams.value.find((t) => t.slug === teamSlug.value) ?? null);

  /** Whether the user's role in the current team allows an action (the Server decides). */
  function can(min: Role): boolean {
    return atLeast(team.value?.role, min);
  }

  function accept(value: Me): void {
    setCsrfToken(value.csrf_token);
    mustChangePassword.value = value.user.must_change_password;
    me.value = value.user.must_change_password ? null : value;
    if (me.value && !team.value) selectTeam(me.value.teams[0]?.slug ?? null);
  }

  /** Read the session from the Server; true when someone is logged in. */
  async function load(): Promise<boolean> {
    try {
      accept(await api.me());
    } catch (error) {
      // Only the Server's answer ends a session; an unreachable Server keeps it.
      if (!(error instanceof ApiError)) throw error;
      const mustChange = error.code === "PASSWORD_CHANGE_REQUIRED";
      if (!mustChange && error.status !== 401) throw error;
      clear();
      mustChangePassword.value = mustChange;
    } finally {
      loaded.value = true;
    }
    return loggedIn.value;
  }

  async function login(username: string, password: string): Promise<void> {
    accept(await api.login(username, password));
    loaded.value = true;
  }

  async function changePassword(oldPassword: string, newPassword: string): Promise<void> {
    await api.changePassword(oldPassword, newPassword);
    await load();
  }

  async function logout(): Promise<void> {
    try {
      await api.logout();
    } finally {
      clear();
    }
  }

  function clear(): void {
    me.value = null;
    mustChangePassword.value = false;
    setCsrfToken("");
  }

  function selectTeam(slug: string | null): void {
    teamSlug.value = slug;
    if (slug) localStorage.setItem(TEAM_KEY, slug);
    else localStorage.removeItem(TEAM_KEY);
  }

  return {
    me,
    loaded,
    loggedIn,
    mustChangePassword,
    teams,
    team,
    teamSlug,
    load,
    login,
    changePassword,
    logout,
    clear,
    selectTeam,
    can,
  };
});
