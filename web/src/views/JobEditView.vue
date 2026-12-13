<script setup lang="ts">
import { ElMessage } from "element-plus";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Credential, TeamGitServer } from "@/api/types";
import ServerSelect from "@/components/ServerSelect.vue";
import { inspectionPassed, inspectionProblem, useInspection } from "@/composables/inspection";
import { errorText } from "@/i18n";
import {
  draftFromJob,
  emptyDraft,
  newRemote,
  newRule,
  orphanedRules,
  POLL_MINUTES,
  RECONCILE_HOURS,
  TIMEOUT_MINUTES,
  toInput,
  type JobDraft,
  type RemoteDraft,
} from "@/jobForm";

const { t } = useI18n();
const route = useRoute();
const router = useRouter();
const team = String(route.params.team);
const jobId = route.params.jobId ? String(route.params.jobId) : null;

const draft = ref<JobDraft | null>(null);
const version = ref(0);
const servers = ref<TeamGitServer[]>([]);
const credentials = ref<Credential[]>([]);
const loadError = ref("");
const missing = ref(false);
const saveError = ref("");
const conflict = ref(false);
const saving = ref(false);

// What the last connection test was for: a later change to that remote hides its result.
const testing = ref<string | null>(null);
const testSubject = (remote: RemoteDraft) => JSON.stringify([remote.key, remote.credential_id, remote.repo_path.trim()]);
const test = useInspection(team);

const targets = computed(() => draft.value?.remotes.filter((r) => r.role === "target") ?? []);
const orphans = computed(() => new Set(draft.value ? orphanedRules(draft.value).map((r) => r.key) : []));

function credentialsFor(serverId: string): Credential[] {
  return credentials.value.filter((c) => c.git_server_id === serverId);
}

/** A target needs write access: a server the new role cannot use is cleared with its credential. */
function onRoleChange(remote: RemoteDraft): void {
  const server = servers.value.find((s) => s.id === remote.git_server_id);
  const enough = remote.role === "target" ? server?.access === "write" : server?.access === "read" || server?.access === "write";
  if (server && !enough) {
    remote.git_server_id = "";
    remote.credential_id = "";
  }
}

function onServerChange(remote: RemoteDraft): void {
  if (!credentialsFor(remote.git_server_id).some((c) => c.id === remote.credential_id)) {
    remote.credential_id = "";
  }
}

async function testRemote(remote: RemoteDraft): Promise<void> {
  testing.value = testSubject(remote);
  await test.start({ credential_id: remote.credential_id, repo_path: remote.repo_path.trim() });
}

function testText(remote: RemoteDraft): { ok: boolean; text: string } | null {
  if (testing.value !== testSubject(remote) || test.running.value) return null;
  if (test.error.value) return { ok: false, text: test.error.value };
  if (!test.result.value) return null;
  return inspectionPassed(test.result.value)
    ? { ok: true, text: t("jobEdit.testOk") }
    : { ok: false, text: inspectionProblem(test.result.value) };
}

function removeRemote(index: number): void {
  draft.value?.remotes.splice(index, 1);
}

/** What the Server would refuse anyway, said before sending. */
function problems(d: JobDraft): string[] {
  const out: string[] = [];
  if (!d.name.trim()) out.push(t("jobEdit.check.name"));
  if (!d.remotes.some((r) => r.role === "source")) out.push(t("jobEdit.check.source"));
  if (!d.remotes.some((r) => r.role === "target")) out.push(t("jobEdit.check.target"));
  if (d.remotes.some((r) => !r.name.trim() || !r.git_server_id || !r.repo_path.trim() || !r.credential_id)) {
    out.push(t("jobEdit.check.remote"));
  }
  if (d.mode === "mapping") {
    if (d.rules.length === 0) out.push(t("jobEdit.check.rules"));
    if (d.rules.some((r) => !r.source_pattern.trim())) out.push(t("jobEdit.check.pattern"));
    if (orphans.value.size) out.push(t("jobEdit.check.orphan"));
  } else if (d.mirror_namespaces.length === 0) {
    out.push(t("jobEdit.check.namespaces"));
  }
  return out;
}

async function save(): Promise<void> {
  if (!draft.value) return;
  const found = problems(draft.value);
  saveError.value = found.join(t("jobEdit.check.separator"));
  conflict.value = false;
  if (found.length) return;
  saving.value = true;
  try {
    const body = toInput(draft.value);
    const out = jobId
      ? await api.updateJob(team, jobId, body, version.value)
      : await api.createJob(team, body);
    ElMessage.success(out.revision_created ? t("jobEdit.saved", { n: out.job.current_revision }) : t("jobEdit.unchanged"));
    await router.push({ name: "job", params: { team, jobId: out.job.id } });
  } catch (exc) {
    conflict.value = exc instanceof ApiError && exc.code === "VERSION_CONFLICT";
    saveError.value = errorText(exc);
  } finally {
    saving.value = false;
  }
}

function cancel(): void {
  void router.push(jobId ? { name: "job", params: { team, jobId } } : { name: "overview", params: { team } });
}

async function load(): Promise<void> {
  loadError.value = "";
  conflict.value = false;
  saveError.value = "";
  try {
    const [s, c, job] = await Promise.all([
      api.gitServers(team),
      api.credentials(team),
      jobId ? api.job(team, jobId) : Promise.resolve(null),
    ]);
    servers.value = s.items;
    credentials.value = c.items;
    draft.value = job ? draftFromJob(job) : emptyDraft();
    version.value = job?.version ?? 0;
  } catch (exc) {
    if (exc instanceof ApiError && exc.status === 404) missing.value = true;
    else loadError.value = errorText(exc);
  }
}

onMounted(load);
</script>

<template>
  <div class="page">
    <el-result v-if="missing" icon="warning" :title="t('job.notFound')" />
    <el-alert v-else-if="loadError" :title="loadError" type="error" :closable="false" show-icon>
      <el-button size="small" @click="load">{{ t("app.retry") }}</el-button>
    </el-alert>
    <template v-else-if="draft">
      <div class="page-header">
        <h1>{{ jobId ? t("jobEdit.editTitle") : t("jobEdit.newTitle") }}</h1>
      </div>
      <el-form label-width="120px" class="form" @submit.prevent="save">
        <h3>{{ t("jobEdit.basics") }}</h3>
        <el-form-item :label="t('jobEdit.name')" required>
          <el-input v-model="draft.name" maxlength="200" class="medium" />
        </el-form-item>
        <el-form-item :label="t('jobEdit.enabled')">
          <el-switch v-model="draft.enabled" />
        </el-form-item>
        <el-form-item :label="t('jobEdit.timeout')">
          <el-input-number v-model="draft.timeoutMinutes" :min="TIMEOUT_MINUTES.min" :max="TIMEOUT_MINUTES.max" />
          <span class="unit">{{ t("jobEdit.minutes") }}</span>
        </el-form-item>

        <h3>{{ t("jobEdit.triggers") }}</h3>
        <el-form-item :label="t('job.poll')">
          <el-switch
            :model-value="draft.pollMinutes !== null"
            @update:model-value="(on: string | number | boolean) => draft && (draft.pollMinutes = on ? POLL_MINUTES.default : null)"
          />
          <template v-if="draft.pollMinutes !== null">
            <el-input-number v-model="draft.pollMinutes" :min="POLL_MINUTES.min" :max="POLL_MINUTES.max" class="gap" />
            <span class="unit">{{ t("jobEdit.minutes") }}</span>
          </template>
        </el-form-item>
        <el-form-item :label="t('job.reconcile')">
          <el-switch
            :model-value="draft.reconcileHours !== null"
            @update:model-value="(on: string | number | boolean) => draft && (draft.reconcileHours = on ? RECONCILE_HOURS.default : null)"
          />
          <template v-if="draft.reconcileHours !== null">
            <el-input-number
              v-model="draft.reconcileHours"
              :min="RECONCILE_HOURS.min"
              :max="RECONCILE_HOURS.max"
              class="gap"
            />
            <span class="unit">{{ t("jobEdit.hours") }}</span>
          </template>
        </el-form-item>
        <el-form-item>
          <span class="help">{{ t("jobEdit.webhookHint") }}</span>
        </el-form-item>

        <h3>{{ t("job.remotes") }}</h3>
        <el-table :data="draft.remotes" row-key="key" size="small" class="block">
          <el-table-column :label="t('job.remote.name')" width="140">
            <template #default="{ row }"><el-input v-model="row.name" size="small" maxlength="100" /></template>
          </el-table-column>
          <el-table-column :label="t('job.remote.role')" width="110">
            <template #default="{ row }">
              <el-select v-model="row.role" size="small" @change="onRoleChange(row as RemoteDraft)">
                <el-option :label="t('enums.role.source')" value="source" />
                <el-option :label="t('enums.role.target')" value="target" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column :label="t('jobEdit.server')" width="200">
            <template #default="{ row }">
              <ServerSelect
                v-model="row.git_server_id"
                :servers="servers"
                :need="row.role === 'target' ? 'write' : 'read'"
                size="small"
                @change="onServerChange(row as RemoteDraft)"
              />
            </template>
          </el-table-column>
          <el-table-column :label="t('job.remote.repo')" min-width="200">
            <template #default="{ row }">
              <el-input v-model="row.repo_path" size="small" :placeholder="t('jobEdit.repoPlaceholder')" />
            </template>
          </el-table-column>
          <el-table-column :label="t('jobEdit.credential')" width="180">
            <template #default="{ row }">
              <el-select v-model="row.credential_id" size="small" :disabled="!row.git_server_id" :placeholder="t('jobEdit.chooseCredential')">
                <el-option
                  v-for="c in credentialsFor(row.git_server_id)"
                  :key="c.id"
                  :label="c.name"
                  :value="c.id"
                  :disabled="!c.usable"
                />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column :label="t('job.remote.enabled')" width="70">
            <template #default="{ row }"><el-switch v-model="row.enabled" size="small" /></template>
          </el-table-column>
          <el-table-column :label="t('jobEdit.actions')" width="220" fixed="right">
            <template #default="{ row, $index }">
              <el-button
                size="small"
                :disabled="!row.credential_id || !row.repo_path.trim()"
                :loading="test.running.value && testing === testSubject(row as RemoteDraft)"
                @click="testRemote(row as RemoteDraft)"
              >
                {{ t("jobEdit.test") }}
              </el-button>
              <el-button size="small" type="danger" text @click="removeRemote($index)">{{ t("app.remove") }}</el-button>
              <div v-if="testText(row as RemoteDraft)" :class="testText(row as RemoteDraft)?.ok ? 'ok' : 'bad'">{{ testText(row as RemoteDraft)?.text }}</div>
            </template>
          </el-table-column>
        </el-table>
        <el-button size="small" @click="draft.remotes.push(newRemote('source'))">{{ t("jobEdit.addSource") }}</el-button>
        <el-button size="small" @click="draft.remotes.push(newRemote('target'))">{{ t("jobEdit.addTarget") }}</el-button>

        <h3>{{ t("jobEdit.refs") }}</h3>
        <el-form-item :label="t('job.mode')">
          <el-radio-group v-model="draft.mode">
            <el-radio value="mapping">{{ t("enums.mode.mapping") }}</el-radio>
            <el-radio value="mirror">{{ t("enums.mode.mirror") }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <template v-if="draft.mode === 'mirror'">
          <el-form-item :label="t('job.mirrorNamespaces')">
            <el-input-tag v-model="draft.mirror_namespaces" class="medium" />
          </el-form-item>
          <el-form-item>
            <el-alert type="warning" :closable="false" :title="t('jobEdit.mirrorWarning')" />
          </el-form-item>
        </template>
        <template v-else>
          <el-card v-for="(rule, i) in draft.rules" :key="rule.key" shadow="never" class="rule">
            <template #header>
              <div class="rule-header">
                <span>{{ t("jobEdit.ruleN", { n: i + 1 }) }}</span>
                <span class="spacer" />
                <el-button size="small" text :disabled="i === 0" @click="draft.rules.splice(i - 1, 0, ...draft.rules.splice(i, 1))">
                  {{ t("jobEdit.up") }}
                </el-button>
                <el-button
                  size="small"
                  text
                  :disabled="i === draft.rules.length - 1"
                  @click="draft.rules.splice(i + 1, 0, ...draft.rules.splice(i, 1))"
                >
                  {{ t("jobEdit.down") }}
                </el-button>
                <el-button size="small" type="danger" text @click="draft.rules.splice(i, 1)">{{ t("app.remove") }}</el-button>
              </div>
            </template>
            <el-form-item :label="t('job.rule.source')" required>
              <el-input v-model="rule.source_pattern" class="medium mono" :placeholder="t('jobEdit.sourcePlaceholder')" />
            </el-form-item>
            <el-form-item :label="t('job.rule.target')">
              <el-input v-model="rule.target_pattern" class="medium mono" :placeholder="t('jobEdit.targetPlaceholder')" />
            </el-form-item>
            <el-form-item :label="t('job.rule.excludes')">
              <el-input-tag v-model="rule.excludes" class="medium" :placeholder="t('jobEdit.excludesPlaceholder')" />
            </el-form-item>
            <el-form-item :label="t('job.rule.nonFf')">
              <el-select v-model="rule.non_ff" class="short">
                <el-option v-for="v in ['reject', 'skip', 'force']" :key="v" :label="t(`enums.nonFf.${v}`)" :value="v" />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('job.rule.targets')">
              <el-select v-model="rule.targets" multiple class="medium" :placeholder="t('job.rule.allTargets')">
                <el-option v-for="r in targets" :key="r.key" :label="r.name || t('jobEdit.unnamed')" :value="r.key" />
              </el-select>
              <div v-if="orphans.has(rule.key)" class="bad">{{ t("jobEdit.check.orphan") }}</div>
            </el-form-item>
            <el-form-item :label="t('job.rule.prune')">
              <el-switch v-model="rule.prune" />
              <!-- UX-RULE-01 -->
              <el-alert v-if="rule.prune" type="warning" :closable="false" :title="t('jobEdit.pruneWarning')" class="gap-top" />
            </el-form-item>
          </el-card>
          <el-button size="small" @click="draft.rules.push(newRule())">{{ t("jobEdit.addRule") }}</el-button>
        </template>

        <el-alert v-if="saveError" :title="saveError" type="error" :closable="false" show-icon class="gap-top">
          <el-button v-if="conflict" size="small" @click="load">{{ t("jobEdit.reload") }}</el-button>
        </el-alert>
        <div class="actions">
          <el-button type="primary" native-type="submit" :loading="saving">{{ t("app.save") }}</el-button>
          <el-button @click="cancel">{{ t("app.cancel") }}</el-button>
        </div>
      </el-form>
    </template>
    <div v-else v-loading="true" class="placeholder" />
  </div>
</template>

<style scoped>
.form {
  max-width: 1200px;
}
.block {
  margin-bottom: 8px;
}
.medium {
  width: 420px;
}
.short {
  width: 160px;
}
.unit {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
}
.gap {
  margin-left: 12px;
}
.gap-top {
  margin-top: 8px;
}
.help {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.rule {
  margin-bottom: 12px;
}
.rule-header {
  display: flex;
  align-items: center;
}
.spacer {
  flex: 1;
}
.ok {
  color: var(--el-color-success);
  font-size: 12px;
}
.bad {
  color: var(--el-color-danger);
  font-size: 12px;
}
.actions {
  display: flex;
  gap: 12px;
  margin-top: 24px;
}
.placeholder {
  height: 200px;
}
</style>
