import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router";

import { useSession } from "@/stores/session";

declare module "vue-router" {
  interface RouteMeta {
    public?: boolean;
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
      { path: "jobs/:jobId", name: "job", component: () => import("@/views/JobView.vue") },
      { path: "runs", name: "runs", component: () => import("@/views/RunsView.vue") },
      { path: "runs/:runId", name: "run", component: () => import("@/views/RunView.vue") },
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
  }
  return true;
});
