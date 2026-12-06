<script setup lang="ts">
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";

import { api } from "@/api/endpoints";
import AuditTable from "@/components/AuditTable.vue";

// The team's operation audit, for owners, maintainers and operators (REQ-AUD-04).
const { t } = useI18n();
const route = useRoute();
const team = String(route.params.team);

const TEAM_ACTIONS = [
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
  "team.member.set",
  "team.member.remove",
];
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("audit.title") }}</h1>
    </div>
    <AuditTable :fetch="(query) => api.auditLogs(team, query)" :actions="TEAM_ACTIONS" />
  </div>
</template>
