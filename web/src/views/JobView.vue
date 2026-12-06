<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, useRoute } from "vue-router";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Job } from "@/api/types";
import RunTable from "@/components/RunTable.vue";
import StatusTag from "@/components/StatusTag.vue";
import { usePaged } from "@/composables/paged";
import { dateTime, duration, shortSha } from "@/format";
import { codeText, errorText } from "@/i18n";

const { t } = useI18n();
const route = useRoute();
const team = String(route.params.team);
const jobId = String(route.params.jobId);

const job = ref<Job | null>(null);
const missing = ref(false);
const error = ref("");
const tab = ref("refs");
const ALL = "all"; // Element Plus shows its placeholder for an empty value
const refStatus = ref(ALL);

const remoteNames = computed(() =>
  Object.fromEntries((job.value?.remotes ?? []).map((r) => [r.id, r.name])),
);
const ITEM_STATUSES = ["success", "failed", "skipped", "invalid"];

const refs = usePaged((cursor) => api.refStates(team, jobId, {
    status: refStatus.value === ALL ? undefined : refStatus.value,
    cursor,
  }));
const runs = usePaged((cursor) => api.runs(team, { job_id: jobId, cursor }));

function interval(seconds: number | null): string {
  return seconds ? duration(new Date(0).toISOString(), new Date(seconds * 1000).toISOString()) : t("job.off");
}

watch(refStatus, () => void refs.reload());
watch(tab, (value) => {
  if (value === "runs" && runs.items.value.length === 0) void runs.reload();
});

onMounted(async () => {
  try {
    job.value = await api.job(team, jobId);
    void refs.reload();
  } catch (exc) {
    if (exc instanceof ApiError && exc.status === 404) missing.value = true;
    else error.value = errorText(exc);
  }
});
</script>

<template>
  <div class="page">
    <el-result v-if="missing" icon="warning" :title="t('job.notFound')" />
    <el-alert v-else-if="error" :title="error" type="error" :closable="false" show-icon />
    <template v-else-if="job">
      <div class="page-header">
        <h1>{{ job.name }}</h1>
        <StatusTag kind="health" :value="job.health" />
        <el-tag v-if="!job.enabled" type="info" size="small">{{ t("job.disabled") }}</el-tag>
      </div>
      <el-descriptions :column="3" border size="small" class="block">
        <el-descriptions-item :label="t('job.mode')">{{ t(`enums.mode.${job.mode}`) }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.revision')">{{ job.current_revision ?? "" }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.timeout')">{{ interval(job.timeout_seconds) }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.poll')">{{ interval(job.poll_interval_seconds) }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.lastProbe')">{{ job.last_probe_at ? dateTime(job.last_probe_at) : t("app.never") }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.nextProbe')">{{ dateTime(job.next_probe_at) }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.reconcile')">{{ interval(job.reconcile_interval_seconds) }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.nextReconcile')">{{ dateTime(job.next_reconcile_at) }}</el-descriptions-item>
        <el-descriptions-item :label="t('job.probeError')">
          <el-tooltip v-if="job.probe_error" :content="job.probe_error.message">
            <el-tag type="danger" size="small">{{ codeText(job.probe_error.code) }}</el-tag>
          </el-tooltip>
          <span v-else>{{ t("app.none") }}</span>
        </el-descriptions-item>
      </el-descriptions>

      <el-tabs v-model="tab">
        <el-tab-pane :label="t('job.tabs.refs')" name="refs">
          <el-form inline size="small">
            <el-form-item :label="t('job.refs.statusFilter')">
              <el-select v-model="refStatus" class="filter">
                <el-option :label="t('job.refs.all')" :value="ALL" />
                <el-option v-for="s in ITEM_STATUSES" :key="s" :label="t(`enums.itemStatus.${s}`)" :value="s" />
              </el-select>
            </el-form-item>
          </el-form>
          <el-alert v-if="refs.error.value" :title="refs.error.value" type="error" :closable="false" />
          <el-table v-loading="refs.loading.value" :data="refs.items.value" size="small" :empty-text="t('app.empty')">
            <el-table-column :label="t('job.refs.target')" width="120">
              <template #default="{ row }">{{ remoteNames[row.target_remote_id] ?? row.target_remote_id }}</template>
            </el-table-column>
            <el-table-column :label="t('job.refs.targetRef')" min-width="200">
              <template #default="{ row }"><span class="mono">{{ row.target_ref }}</span></template>
            </el-table-column>
            <el-table-column :label="t('job.refs.sourceRef')" min-width="200">
              <template #default="{ row }"><span class="mono">{{ row.source_ref }}</span></template>
            </el-table-column>
            <el-table-column :label="t('job.refs.status')" width="100">
              <template #default="{ row }"><StatusTag kind="itemStatus" :value="row.status" /></template>
            </el-table-column>
            <el-table-column :label="t('job.refs.sourceSha')" width="110">
              <template #default="{ row }"><span class="mono">{{ shortSha(row.source_sha) }}</span></template>
            </el-table-column>
            <el-table-column :label="t('job.refs.targetSha')" width="110">
              <template #default="{ row }"><span class="mono">{{ shortSha(row.target_sha) }}</span></template>
            </el-table-column>
            <el-table-column :label="t('job.refs.reason')" min-width="140" show-overflow-tooltip>
              <template #default="{ row }">{{ codeText(row.reason_code) }}</template>
            </el-table-column>
            <el-table-column :label="t('job.refs.scannedAt')" width="170">
              <template #default="{ row }">{{ dateTime(row.scanned_at) }}</template>
            </el-table-column>
            <el-table-column :label="t('job.refs.changedAt')" width="170">
              <template #default="{ row }">{{ dateTime(row.changed_at) }}</template>
            </el-table-column>
            <el-table-column :label="t('job.refs.lastRun')" width="90">
              <template #default="{ row }">
                <RouterLink :to="{ name: 'run', params: { team, runId: row.last_run_id } }">#</RouterLink>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="refs.cursor.value" class="load-more">
            <el-button :loading="refs.loading.value" @click="refs.more">{{ t("app.loadMore") }}</el-button>
          </div>
        </el-tab-pane>

        <el-tab-pane :label="t('job.tabs.runs')" name="runs">
          <el-alert v-if="runs.error.value" :title="runs.error.value" type="error" :closable="false" />
          <div v-loading="runs.loading.value && runs.items.value.length === 0">
            <RunTable :runs="runs.items.value" :team="team" />
          </div>
          <div v-if="runs.cursor.value" class="load-more">
            <el-button :loading="runs.loading.value" @click="runs.more">{{ t("app.loadMore") }}</el-button>
          </div>
        </el-tab-pane>

        <el-tab-pane :label="t('job.tabs.config')" name="config">
          <h3>{{ t("job.remotes") }}</h3>
          <el-table :data="job.remotes" size="small">
            <el-table-column :label="t('job.remote.name')" prop="name" width="140" />
            <el-table-column :label="t('job.remote.role')" width="90">
              <template #default="{ row }">{{ t(`enums.role.${row.role}`) }}</template>
            </el-table-column>
            <el-table-column :label="t('job.remote.repo')" min-width="220">
              <template #default="{ row }"><span class="mono">{{ row.repo_path }}</span></template>
            </el-table-column>
            <el-table-column :label="t('job.remote.enabled')" width="80">
              <template #default="{ row }"><el-switch :model-value="row.enabled" disabled size="small" /></template>
            </el-table-column>
          </el-table>
          <template v-if="job.mode === 'mirror'">
            <h3>{{ t("job.mirrorNamespaces") }}</h3>
            <el-tag v-for="ns in job.mirror_namespaces" :key="ns" class="ns" type="info">{{ ns }}</el-tag>
          </template>
          <template v-else>
            <h3>{{ t("job.rules") }}</h3>
            <el-table :data="job.rules" size="small">
              <el-table-column :label="t('job.rule.source')" min-width="180">
                <template #default="{ row }"><span class="mono">{{ row.source_pattern }}</span></template>
              </el-table-column>
              <el-table-column :label="t('job.rule.target')" min-width="180">
                <template #default="{ row }"><span class="mono">{{ row.target_pattern }}</span></template>
              </el-table-column>
              <el-table-column :label="t('job.rule.excludes')" min-width="140">
                <template #default="{ row }"><span class="mono">{{ row.excludes.join(", ") }}</span></template>
              </el-table-column>
              <el-table-column :label="t('job.rule.nonFf')" width="100">
                <template #default="{ row }">{{ t(`enums.nonFf.${row.non_ff}`) }}</template>
              </el-table-column>
              <el-table-column :label="t('job.rule.prune')" width="90">
                <template #default="{ row }"><el-switch :model-value="row.prune" disabled size="small" /></template>
              </el-table-column>
              <el-table-column :label="t('job.rule.targets')" min-width="120">
                <template #default="{ row }">{{ row.targets ? row.targets.join(", ") : t("job.rule.allTargets") }}</template>
              </el-table-column>
            </el-table>
          </template>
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
.filter {
  width: 140px;
}
.ns {
  margin-right: 8px;
}
.placeholder {
  height: 200px;
}
</style>
