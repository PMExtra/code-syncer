<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, useRoute } from "vue-router";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Job, RunDetail } from "@/api/types";
import QueueReason from "@/components/QueueReason.vue";
import StatusTag from "@/components/StatusTag.vue";
import { usePaged } from "@/composables/paged";
import { dateTime, duration, shortSha } from "@/format";
import { codeText, errorText } from "@/i18n";

const { t } = useI18n();
const route = useRoute();
const team = String(route.params.team);
const runId = String(route.params.runId);

const run = ref<RunDetail | null>(null);
const job = ref<Job | null>(null);
const jobState = ref<"loading" | "deleted" | "failed">("loading");
const missing = ref(false);
const error = ref("");
const tab = ref("results");
const log = ref<string | null>(null);
const logError = ref("");

const remoteNames = computed(() =>
  Object.fromEntries((job.value?.remotes ?? []).map((r) => [r.id, r.name])),
);
const results = usePaged((cursor) => api.runResults(team, runId, cursor));

async function loadLog(): Promise<void> {
  logError.value = "";
  try {
    log.value = await api.runLog(team, runId);
  } catch (exc) {
    logError.value = errorText(exc);
  }
}

watch(tab, (value) => {
  if (value === "log" && log.value === null) void loadLog();
});

onMounted(async () => {
  try {
    run.value = await api.run(team, runId);
  } catch (exc) {
    if (exc instanceof ApiError && exc.status === 404) missing.value = true;
    else error.value = errorText(exc);
    return;
  }
  void results.reload();
  try {
    job.value = await api.job(team, run.value.job_id);
  } catch (exc) {
    // Without the job, remotes show by id.
    jobState.value = exc instanceof ApiError && exc.status === 404 ? "deleted" : "failed";
  }
});
</script>

<template>
  <div class="page">
    <el-result v-if="missing" icon="warning" :title="t('run.notFound')" />
    <el-alert v-else-if="error" :title="error" type="error" :closable="false" show-icon />
    <template v-else-if="run">
      <div class="page-header">
        <h1>{{ t("run.title") }}</h1>
        <StatusTag kind="runStatus" :value="run.status" />
        <QueueReason :reason="run.queue_reason" />
        <el-tag v-if="run.dry_run" size="small">{{ t("run.dryRun") }}</el-tag>
        <el-tag v-if="run.cancel_requested" size="small" type="warning">{{ t("run.cancelRequested") }}</el-tag>
      </div>
      <el-descriptions :column="3" border size="small" class="block">
        <el-descriptions-item :label="t('run.job')">
          <RouterLink v-if="job" :to="{ name: 'job', params: { team, jobId: run.job_id } }">{{ job.name }}</RouterLink>
          <span v-else-if="jobState === 'deleted'">{{ t("run.deletedJob") }}</span>
          <span v-else class="mono">{{ run.job_id }}</span>
        </el-descriptions-item>
        <el-descriptions-item :label="t('run.revision')">{{ run.config_revision ?? "" }}</el-descriptions-item>
        <el-descriptions-item :label="t('run.scope')">
          <span v-if="run.scope" class="mono">{{ run.scope.join(", ") }}</span>
          <span v-else>{{ t("run.allRefs") }}</span>
        </el-descriptions-item>
        <el-descriptions-item :label="t('run.createdAt')">{{ dateTime(run.created_at) }}</el-descriptions-item>
        <el-descriptions-item :label="t('run.startedAt')">{{ dateTime(run.started_at) }}</el-descriptions-item>
        <el-descriptions-item :label="t('run.finishedAt')">{{ dateTime(run.finished_at) }}</el-descriptions-item>
        <el-descriptions-item :label="t('run.duration')">{{ duration(run.started_at, run.finished_at) }}</el-descriptions-item>
        <el-descriptions-item :label="t('run.changes')">
          <el-switch :model-value="run.has_changes" disabled size="small" />
        </el-descriptions-item>
        <el-descriptions-item :label="t('run.worker')"><span class="mono">{{ run.worker_id ?? "" }}</span></el-descriptions-item>
        <el-descriptions-item v-if="run.error_code" :label="t('run.error')" :span="3">
          <el-tag type="danger" size="small">{{ codeText(run.error_code) }}</el-tag>
          <span class="message mono">{{ run.error_message }}</span>
        </el-descriptions-item>
      </el-descriptions>

      <h3>{{ t("run.triggers") }}</h3>
      <el-table :data="run.triggers" size="small" class="block">
        <el-table-column :label="t('run.trigger')" width="100">
          <template #default="{ row }">{{ t(`enums.trigger.${row.type}`) }}</template>
        </el-table-column>
        <el-table-column :label="t('run.createdAt')" width="170">
          <template #default="{ row }">{{ dateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column :label="t('run.triggerRefs')" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <span v-if="row.refs" class="mono">{{ row.refs.join(", ") }}</span>
            <span v-else>{{ t("run.allRefs") }}</span>
          </template>
        </el-table-column>
        <el-table-column :label="t('run.triggerDetail')" prop="detail" min-width="160" show-overflow-tooltip />
      </el-table>

      <el-tabs v-model="tab">
        <el-tab-pane :label="t('run.tabs.results')" name="results">
          <el-alert v-if="results.error.value" :title="results.error.value" type="error" :closable="false" />
          <el-table v-loading="results.loading.value" :data="results.items.value" size="small" :empty-text="t('app.empty')">
            <el-table-column :label="t('run.result.target')" width="120">
              <template #default="{ row }">{{ remoteNames[row.target_remote_id] ?? row.target_remote_id }}</template>
            </el-table-column>
            <el-table-column :label="t('run.result.sourceRef')" min-width="180">
              <template #default="{ row }"><span class="mono">{{ row.source_ref }}</span></template>
            </el-table-column>
            <el-table-column :label="t('run.result.targetRef')" min-width="180">
              <template #default="{ row }"><span class="mono">{{ row.target_ref }}</span></template>
            </el-table-column>
            <el-table-column :label="t('run.result.action')" width="100">
              <template #default="{ row }">{{ t(`enums.action.${row.action}`) }}</template>
            </el-table-column>
            <el-table-column :label="t('run.result.change')" width="200">
              <template #default="{ row }">
                <span class="mono">{{ shortSha(row.old_sha) }} → {{ shortSha(row.new_sha) }}</span>
              </template>
            </el-table-column>
            <el-table-column :label="t('run.result.status')" width="100">
              <template #default="{ row }"><StatusTag kind="itemStatus" :value="row.status" /></template>
            </el-table-column>
            <el-table-column :label="t('run.result.reason')" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">
                <span>{{ codeText(row.reason_code) }}</span>
                <span v-if="row.message" class="message">{{ row.message }}</span>
              </template>
            </el-table-column>
            <el-table-column :label="t('run.result.rule')" width="120" show-overflow-tooltip>
              <template #default="{ row }"><span class="mono">{{ row.rule_key }}</span></template>
            </el-table-column>
          </el-table>
          <div v-if="results.cursor.value" class="load-more">
            <el-button :loading="results.loading.value" @click="results.more">{{ t("app.loadMore") }}</el-button>
          </div>
        </el-tab-pane>
        <el-tab-pane :label="t('run.tabs.log')" name="log">
          <el-alert v-if="logError" :title="logError" type="error" :closable="false" />
          <pre v-else-if="log" class="log mono">{{ log }}</pre>
          <el-empty v-else-if="log === ''" :description="t('run.emptyLog')" />
          <div v-else v-loading="true" class="placeholder" />
        </el-tab-pane>
      </el-tabs>
    </template>
    <div v-else v-loading="true" class="placeholder" />
  </div>
</template>

<style scoped>
.block {
  margin-bottom: 16px;
}
.message {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
}
.log {
  max-height: 600px;
  overflow: auto;
  padding: 12px;
  background: var(--el-fill-color-light);
  white-space: pre-wrap;
  word-break: break-all;
}
.placeholder {
  height: 200px;
}
</style>
