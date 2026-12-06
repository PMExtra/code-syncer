<script setup lang="ts">
import { onMounted } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, useRouter } from "vue-router";

import { useSession } from "@/stores/session";

const { t } = useI18n();
const session = useSession();
const router = useRouter();

async function logout(): Promise<void> {
  await session.logout();
  await router.push({ name: "login" });
}

onMounted(() => {
  const slug = session.team?.slug ?? session.teams[0]?.slug;
  if (slug) void router.replace({ name: "overview", params: { team: slug } });
});
</script>

<template>
  <div class="page">
    <el-empty v-if="session.teams.length === 0" :description="t('home.noTeam')">
      <RouterLink v-if="session.me?.user.is_platform_admin" :to="{ name: 'admin-teams' }" class="el-button el-button--primary">
        {{ t("admin.title") }}
      </RouterLink>
      <el-button @click="logout">{{ t("nav.logout") }}</el-button>
    </el-empty>
  </div>
</template>
