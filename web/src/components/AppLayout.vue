<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, RouterView, useRoute, useRouter } from "vue-router";

import { useSession } from "@/stores/session";

const { t } = useI18n();
const session = useSession();
const route = useRoute();
const router = useRouter();

const team = computed(() => String(route.params.team));
const MENU = ["runs", "credentials", "notifications", "members", "audit"];
const activeMenu = computed(() => {
  const name = String(route.name);
  return MENU.find((m) => name === m || (m === "runs" && name === "run")) ?? "overview";
});

function switchTeam(slug: string): void {
  session.selectTeam(slug);
  void router.push({ name: "overview", params: { team: slug } });
}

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
      <RouterLink class="brand" :to="{ name: 'overview', params: { team } }">{{ t("app.name") }}</RouterLink>
      <el-menu mode="horizontal" :default-active="activeMenu" :ellipsis="false" class="menu" router>
        <el-menu-item index="overview" :route="{ name: 'overview', params: { team } }">
          {{ t("nav.overview") }}
        </el-menu-item>
        <el-menu-item index="runs" :route="{ name: 'runs', params: { team } }">
          {{ t("nav.runs") }}
        </el-menu-item>
        <el-menu-item index="credentials" :route="{ name: 'credentials', params: { team } }">
          {{ t("nav.credentials") }}
        </el-menu-item>
        <el-menu-item index="notifications" :route="{ name: 'notifications', params: { team } }">
          {{ t("nav.notifications") }}
        </el-menu-item>
        <el-menu-item index="members" :route="{ name: 'members', params: { team } }">
          {{ t("nav.members") }}
        </el-menu-item>
        <el-menu-item v-if="session.can('operator')" index="audit" :route="{ name: 'audit', params: { team } }">
          {{ t("nav.audit") }}
        </el-menu-item>
      </el-menu>
      <div class="spacer" />
      <RouterLink v-if="session.me?.user.is_platform_admin" :to="{ name: 'admin-teams' }">{{ t("admin.title") }}</RouterLink>
      <el-select
        :model-value="team"
        :aria-label="t('nav.team')"
        class="team-select"
        @update:model-value="switchTeam"
      >
        <el-option v-for="m in session.teams" :key="m.slug" :label="m.name" :value="m.slug">
          <span>{{ m.name }}</span>
          <span class="role">{{ t(`enums.role.${m.role}`) }}</span>
        </el-option>
      </el-select>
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
      <!-- Views read their route params once: a new path gets a new instance. -->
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
}
.menu {
  border-bottom: none;
}
.spacer {
  flex: 1;
}
.team-select {
  width: 200px;
}
.role {
  float: right;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.main {
  padding: 0;
}
</style>
