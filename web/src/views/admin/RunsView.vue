<script setup lang="ts">
import { onMounted, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";

import { admin, type Team } from "@/api/admin";
import QueueReason from "@/components/QueueReason.vue";
import StatusTag from "@/components/StatusTag.vue";
import { usePaged } from "@/composables/paged";
import { dateTime, duration } from "@/format";
import { codeText } from "@/i18n";

// Every team's runs, status only: results, logs and configuration need membership (REQ-TEAM-02).
const { t } = useI18n();
const ALL = "all";
const STATUSES = ["queued", "running", "succeeded", "partial", "failed", "canceled"];

const teams = ref<Team[]>([]);
const filter = reactive({ team: ALL, status: ALL });
const runs = usePaged((cursor) =>
  admin.runs({
    team_id: filter.team === ALL ? undefined : filter.team,
    status: filter.status === ALL ? undefined : filter.status,
    cursor,
  }),
);

watch(filter, () => void runs.reload(), { deep: true, immediate: true });
onMounted(async () => {
  try {
    teams.value = (await admin.teams()).items;
  } catch {
    // the filter then offers all teams only
  }
});
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-runs") }}</h1>
      <div class="spacer" />
      <el-button @click="runs.reload">{{ t("admin.refresh") }}</el-button>
    </div>
    <el-form inline size="small">
      <el-form-item :label="t('audit.team')">
        <el-select v-model="filter.team" class="filter">
          <el-option :label="t('job.refs.all')" :value="ALL" />
          <el-option v-for="tm in teams" :key="tm.id" :label="tm.name" :value="tm.id" />
        </el-select>
      </el-form-item>
      <el-form-item :label="t('run.status')">
        <el-select v-model="filter.status" class="filter">
          <el-option :label="t('job.refs.all')" :value="ALL" />
          <el-option v-for="s in STATUSES" :key="s" :label="t(`enums.runStatus.${s}`)" :value="s" />
        </el-select>
      </el-form-item>
    </el-form>
    <el-alert v-if="runs.error.value" :title="runs.error.value" type="error" :closable="false" />
    <el-table v-loading="runs.loading.value" :data="runs.items.value" size="small" :empty-text="t('app.empty')">
      <el-table-column :label="t('run.createdAt')" width="170">
        <template #default="{ row }">{{ dateTime(row.created_at) }}</template>
      </el-table-column>
      <el-table-column :label="t('audit.team')" width="130">
        <template #default="{ row }">
          <span>{{ row.team }}</span>
          <el-tag v-if="row.team_deleted" size="small" type="info" class="tag">{{ t("admin.runs.deleted") }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('run.job')" prop="job_name" min-width="160" />
      <el-table-column :label="t('run.status')" width="100">
        <template #default="{ row }">
          <StatusTag kind="runStatus" :value="row.status" />
          <div><QueueReason :reason="row.queue_reason" /></div>
        </template>
      </el-table-column>
      <el-table-column :label="t('run.duration')" width="110">
        <template #default="{ row }">{{ duration(row.started_at, row.finished_at) }}</template>
      </el-table-column>
      <el-table-column :label="t('run.worker')" width="130">
        <template #default="{ row }">{{ row.worker ?? "" }}</template>
      </el-table-column>
      <el-table-column :label="t('run.error')" min-width="220" show-overflow-tooltip>
        <template #default="{ row }">
          <span v-if="row.error_code">{{ codeText(row.error_code) }}</span>
          <span v-if="row.error_message" class="message">{{ row.error_message }}</span>
        </template>
      </el-table-column>
    </el-table>
    <div v-if="runs.cursor.value" class="load-more">
      <el-button :loading="runs.loading.value" @click="runs.more">{{ t("app.loadMore") }}</el-button>
    </div>
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.filter {
  width: 160px;
}
.tag {
  margin-left: 4px;
}
.message {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
}
</style>
