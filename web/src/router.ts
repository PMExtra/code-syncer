import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router";

import type { Role } from "@/api/types";
import { useSession } from "@/stores/session";

declare module "vue-router" {
  interface RouteMeta {
    public?: boolean;
    admin?: boolean; // platform administrators only
    role?: Role; // the least role in the team that the page is for
  }
}

const routes: RouteRecordRaw[] = [
  { path: "/login", name: "login", component: () => import("@/views/LoginView.vue"), meta: { public: true } },
  { path: "/password", name: "password", component: () => import("@/views/PasswordView.vue") },
  { path: "/", name: "home", component: () => import("@/views/HomeView.vue") },
  {
    path: "/t/:team",
    component: () => import("@/components/AppLayout.vue"),
    children: [
      { path: "", name: "overview", component: () => import("@/views/OverviewView.vue") },
      {
        path: "jobs/new",
        name: "job-new",
        component: () => import("@/views/JobEditView.vue"),
        meta: { role: "maintainer" },
      },
      { path: "jobs/:jobId", name: "job", component: () => import("@/views/JobView.vue") },
      {
        path: "jobs/:jobId/edit",
        name: "job-edit",
        component: () => import("@/views/JobEditView.vue"),
        meta: { role: "maintainer" },
      },
      { path: "runs", name: "runs", component: () => import("@/views/RunsView.vue") },
      { path: "runs/:runId", name: "run", component: () => import("@/views/RunView.vue") },
      { path: "credentials", name: "credentials", component: () => import("@/views/CredentialsView.vue") },
      { path: "members", name: "members", component: () => import("@/views/MembersView.vue") },
      { path: "notifications", name: "notifications", component: () => import("@/views/NotificationsView.vue") },
      {
        path: "audit",
        name: "audit",
        component: () => import("@/views/AuditView.vue"),
        meta: { role: "operator" },
      },
      { path: "forbidden", name: "forbidden", component: () => import("@/views/ForbiddenView.vue") },
    ],
  },
  {
    path: "/admin",
    component: () => import("@/components/AdminLayout.vue"),
    meta: { admin: true },
    children: [
      { path: "", redirect: { name: "admin-teams" } },
      { path: "teams", name: "admin-teams", component: () => import("@/views/admin/TeamsView.vue") },
      { path: "users", name: "admin-users", component: () => import("@/views/admin/UsersView.vue") },
      { path: "zones", name: "admin-zones", component: () => import("@/views/admin/ZonesView.vue") },
      { path: "git-servers", name: "admin-servers", component: () => import("@/views/admin/ServersView.vue") },
      { path: "workers", name: "admin-workers", component: () => import("@/views/admin/WorkersView.vue") },
      { path: "runs", name: "admin-runs", component: () => import("@/views/admin/RunsView.vue") },
      {
        path: "notify-settings",
        name: "admin-notify",
        component: () => import("@/views/admin/NotifySettingsView.vue"),
      },
      { path: "audit", name: "admin-audit", component: () => import("@/views/admin/AuditView.vue") },
    ],
  },
  {
    path: "/:pathMatch(.*)*",
    name: "not-found",
    component: () => import("@/views/NotFoundView.vue"),
    meta: { public: true },
  },
];

export const router = createRouter({ history: createWebHistory(), routes });

router.beforeEach(async (to) => {
  const session = useSession();
  if (!session.loaded) {
    try {
      await session.load();
    } catch {
      // The Server cannot be reached: the login page says so when it is used.
    }
  }
  if (to.meta.public) {
    return to.name === "login" && session.loggedIn ? { name: "home" } : true;
  }
  if (!session.loggedIn) {
    return { name: "login", query: to.fullPath === "/" ? {} : { redirect: to.fullPath } };
  }
  if (session.mustChangePassword) return to.name === "password" ? true : { name: "password" };
  // The admin pages look absent to everyone else, as unknown pages do.
  if (to.meta.admin && !session.me?.user.is_platform_admin) {
    return { name: "not-found", params: { pathMatch: to.path.slice(1).split("/") } };
  }
  const slug = to.params.team;
  if (typeof slug === "string") {
    const known = () => session.teams.some((t) => t.slug === slug);
    if (!known()) {
      // The membership may be newer than the session read at page load.
      try {
        await session.load();
      } catch {
        // judged on what is known
      }
      if (!session.loggedIn) return { name: "login", query: { redirect: to.fullPath } };
    }
    // A team the user is not a member of looks absent, as in the API (REQ-TEAM-01).
    if (!known()) {
      return { name: "not-found", params: { pathMatch: to.path.slice(1).split("/") } };
    }
    session.selectTeam(slug);
    if (to.meta.role && !session.can(to.meta.role)) return { name: "forbidden", params: { team: slug } };
  }
  return true;
});
