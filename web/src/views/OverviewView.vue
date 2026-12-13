<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, useRoute } from "vue-router";

import { api } from "@/api/endpoints";
import type { Job } from "@/api/types";
import StatusTag from "@/components/StatusTag.vue";
import { dateTime, number } from "@/format";
import { codeText, errorText } from "@/i18n";
import { useSession } from "@/stores/session";

const { t } = useI18n();
const route = useRoute();
const team = String(route.params.team);
const session = useSession();

const jobs = ref<Job[]>([]);
const loading = ref(true);
const error = ref("");
const onlyFailing = ref(false);

const failing = computed(() => jobs.value.filter((j) => j.enabled && j.health === "failing"));
const disabled = computed(() => jobs.value.filter((j) => !j.enabled));
const shown = computed(() => (onlyFailing.value ? failing.value : jobs.value));

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    jobs.value = (await api.jobs(team)).items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

/** Failing jobs stand out (REQ-UI-01). */
function rowClass({ row }: { row: Job }): string {
  return row.enabled && row.health === "failing" ? "row-failing" : "";
}

function triggers(job: Job): string {
  const parts = [];
  if (job.poll_interval_seconds) parts.push(t("enums.trigger.poll"));
  if (job.reconcile_interval_seconds) parts.push(t("enums.trigger.reconcile"));
  return parts.join(" · ") || t("app.none");
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("overview.title") }}</h1>
      <div class="stats">
        <el-statistic :title="t('overview.total')" :value="jobs.length" :formatter="number" />
        <el-statistic :title="t('overview.failing')" :value="failing.length" :formatter="number" class="failing" />
        <el-statistic :title="t('overview.disabled')" :value="disabled.length" :formatter="number" />
      </div>
      <div class="spacer" />
      <el-switch v-model="onlyFailing" :active-text="t('overview.onlyFailing')" />
      <RouterLink v-if="session.can('maintainer')" :to="{ name: 'job-new', params: { team } }" class="el-button el-button--primary">
        {{ t("overview.newJob") }}
      </RouterLink>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon>
      <el-button size="small" @click="load">{{ t("app.retry") }}</el-button>
    </el-alert>
    <el-table v-loading="loading" :data="shown" :row-class-name="rowClass" :empty-text="t('app.empty')">
      <el-table-column :label="t('overview.name')" min-width="200">
        <template #default="{ row }">
          <RouterLink :to="{ name: 'job', params: { team, jobId: row.id } }">{{ row.name }}</RouterLink>
        </template>
      </el-table-column>
      <el-table-column :label="t('overview.health')" width="100">
        <template #default="{ row }">
          <el-tag v-if="!row.enabled" size="small" type="info">{{ t("job.disabled") }}</el-tag>
          <StatusTag v-else kind="health" :value="row.health" />
        </template>
      </el-table-column>
      <el-table-column :label="t('overview.mode')" width="90">
        <template #default="{ row }">{{ t(`enums.mode.${row.mode}`) }}</template>
      </el-table-column>
      <el-table-column :label="t('overview.revision')" width="100">
        <template #default="{ row }">{{ row.current_revision ?? "" }}</template>
      </el-table-column>
      <el-table-column :label="t('overview.triggers')" width="130">
        <template #default="{ row }">{{ triggers(row as Job) }}</template>
      </el-table-column>
      <el-table-column :label="t('overview.lastProbe')" min-width="200">
        <template #default="{ row }">
          <span>{{ dateTime(row.last_probe_at) }}</span>
          <el-tooltip v-if="row.probe_error" :content="row.probe_error.message">
            <el-tag size="small" type="danger" class="tag">{{ codeText(row.probe_error.code) }}</el-tag>
          </el-tooltip>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.stats {
  display: flex;
  gap: 32px;
  margin-left: 24px;
}
.failing :deep(.el-statistic__content) {
  color: var(--el-color-danger);
}
.spacer {
  flex: 1;
}
.tag {
  margin-left: 8px;
}
</style>
