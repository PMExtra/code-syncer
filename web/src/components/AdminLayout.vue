<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, RouterView, useRoute, useRouter } from "vue-router";

import { useSession } from "@/stores/session";

// Platform administration (REQ-UI-01, REQ-TEAM-02): only for platform administrators.
const { t } = useI18n();
const session = useSession();
const route = useRoute();
const router = useRouter();

const MENU = ["admin-teams", "admin-users", "admin-zones", "admin-servers", "admin-workers", "admin-notify", "admin-runs", "admin-audit"];
const active = computed(() => String(route.name));

async function onCommand(command: string): Promise<void> {
  if (command === "password") {
    await router.push({ name: "password" });
  } else if (command === "logout") {
    await session.logout();
    await router.push({ name: "login" });
  }
}
</script>

<template>
  <el-container class="layout">
    <el-header class="header">
      <RouterLink class="brand" :to="{ name: 'admin-teams' }">{{ t("admin.title") }}</RouterLink>
      <el-menu mode="horizontal" :default-active="active" :ellipsis="false" class="menu" router>
        <el-menu-item v-for="m in MENU" :key="m" :index="m" :route="{ name: m }">{{ t(`admin.nav.${m}`) }}</el-menu-item>
      </el-menu>
      <div class="spacer" />
      <RouterLink v-if="session.teams.length" :to="{ name: 'home' }">{{ t("admin.backToTeams") }}</RouterLink>
      <el-dropdown trigger="click" @command="onCommand">
        <el-button text>{{ session.me?.user.display_name || session.me?.user.username }}</el-button>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item command="password">{{ t("nav.changePassword") }}</el-dropdown-item>
            <el-dropdown-item command="logout">{{ t("nav.logout") }}</el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </el-header>
    <el-main class="main">
      <RouterView :key="route.path" />
    </el-main>
  </el-container>
</template>

<style scoped>
.layout {
  min-height: 100%;
}
.header {
  display: flex;
  align-items: center;
  gap: 16px;
  background: var(--el-bg-color);
  border-bottom: 1px solid var(--el-border-color-light);
}
.brand {
  font-weight: 600;
  font-size: 16px;
  color: inherit;
  text-decoration: none;
  white-space: nowrap;
}
.menu {
  border-bottom: none;
}
.spacer {
  flex: 1;
}
.main {
  padding: 0;
}
</style>
