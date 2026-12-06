<script setup lang="ts">
import { computed, onMounted, ref, useTemplateRef, watch } from "vue";
import { useI18n } from "vue-i18n";

import { admin, type Team } from "@/api/admin";
import type { AuditQuery } from "@/api/endpoints";
import AuditTable from "@/components/AuditTable.vue";

// Every audit record (REQ-AUD-04): the platform's own, and every team's.
const { t } = useI18n();
const ALL = "all";
const PLATFORM = "platform";

const ACTIONS = [
  "user.login",
  "user.login_failed",
  "user.create",
  "user.update",
  "user.delete",
  "user.reset_password",
  "user.reset_password_cli",
  "user.change_password",
  "user.initial_admin",
  "team.create",
  "team.update",
  "team.delete",
  "team.member.set",
  "team.member.remove",
  "zone.create",
  "zone.update",
  "zone.delete",
  "zone_flow_policy.set",
  "zone_flow_policy.remove",
  "git_server.create",
  "git_server.update",
  "git_server.delete",
  "git_server.team_access.set",
  "git_server.team_access.remove",
  "worker.create",
  "worker.update",
  "worker.delete",
  "worker.rotate_token",
  "job.create",
  "job.update",
  "job.delete",
  "credential.create",
  "credential.update",
  "credential.delete",
  "webhook.create",
  "webhook.update",
  "webhook.rotate_secret",
  "webhook.delete",
  "run.trigger",
  "run.cancel",
];

const teams = ref<Team[]>([]);
const scope = ref(ALL);
const table = useTemplateRef<InstanceType<typeof AuditTable>>("table");
const teamNames = computed(() => Object.fromEntries(teams.value.map((tm) => [tm.id, tm.name])));

function fetch(query: AuditQuery) {
  if (scope.value === PLATFORM) return admin.auditLogs({ ...query, platform_only: "true" });
  return admin.auditLogs({ ...query, team_id: scope.value === ALL ? undefined : scope.value });
}

watch(scope, () => void table.value?.reload());
onMounted(async () => {
  try {
    teams.value = (await admin.teams()).items;
  } catch {
    // team ids then show as they are
  }
});
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-audit") }}</h1>
    </div>
    <AuditTable ref="table" :fetch="fetch" :actions="ACTIONS" :teams="teamNames">
      <template #filters>
        <el-form-item :label="t('audit.scope')">
          <el-select v-model="scope" class="scope">
            <el-option :label="t('audit.allScopes')" :value="ALL" />
            <el-option :label="t('audit.platform')" :value="PLATFORM" />
            <el-option v-for="tm in teams" :key="tm.id" :label="tm.name" :value="tm.id" />
          </el-select>
        </el-form-item>
      </template>
    </AuditTable>
  </div>
</template>

<style scoped>
.scope {
  width: 160px;
}
</style>
