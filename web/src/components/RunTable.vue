<script setup lang="ts">
import { useI18n } from "vue-i18n";
import { RouterLink } from "vue-router";

import type { Run } from "@/api/types";
import QueueReason from "@/components/QueueReason.vue";
import StatusTag from "@/components/StatusTag.vue";
import { dateTime, duration } from "@/format";
import { codeText } from "@/i18n";

defineProps<{ runs: Run[]; team: string; jobNames?: Record<string, string> }>();
const { t } = useI18n();
</script>

<template>
  <el-table :data="runs" size="small" :empty-text="t('app.empty')">
    <el-table-column :label="t('run.createdAt')" min-width="170">
      <template #default="{ row }">
        <RouterLink :to="{ name: 'run', params: { team, runId: row.id } }">{{ dateTime(row.created_at) }}</RouterLink>
      </template>
    </el-table-column>
    <el-table-column v-if="jobNames" :label="t('run.job')" min-width="160">
      <template #default="{ row }">
        <RouterLink v-if="jobNames[row.job_id]" :to="{ name: 'job', params: { team, jobId: row.job_id } }">
          {{ jobNames[row.job_id] }}
        </RouterLink>
        <span v-else class="muted">{{ t("run.deletedJob") }}</span>
      </template>
    </el-table-column>
    <el-table-column :label="t('run.status')" width="110">
      <template #default="{ row }">
        <StatusTag kind="runStatus" :value="row.status" />
        <div><QueueReason :reason="row.queue_reason" /></div>
      </template>
    </el-table-column>
    <el-table-column :label="t('run.duration')" width="130">
      <template #default="{ row }">{{ duration(row.started_at, row.finished_at) }}</template>
    </el-table-column>
    <el-table-column :label="t('run.scope')" min-width="160" show-overflow-tooltip>
      <template #default="{ row }">
        <span v-if="row.scope" class="mono">{{ row.scope.join(", ") }}</span>
        <span v-else>{{ t("run.allRefs") }}</span>
      </template>
    </el-table-column>
    <el-table-column :label="t('run.error')" min-width="200" show-overflow-tooltip>
      <template #default="{ row }">{{ codeText(row.error_code) }}</template>
    </el-table-column>
  </el-table>
</template>

<style scoped>
.muted {
  color: var(--el-text-color-secondary);
}
</style>
