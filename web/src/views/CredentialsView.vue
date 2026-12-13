<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";

import { api } from "@/api/endpoints";
import type { Credential, TeamGitServer } from "@/api/types";
import CredentialDialog from "@/components/CredentialDialog.vue";
import { inspectionPassed, inspectionProblem, useInspection } from "@/composables/inspection";
import { dateTime, utcDate } from "@/format";
import { errorText } from "@/i18n";
import { useSession } from "@/stores/session";

// Team credentials: metadata for every member, changes for maintainers (REQ-SRV-03).
const { t } = useI18n();
const route = useRoute();
const session = useSession();
const team = String(route.params.team);

const credentials = ref<Credential[]>([]);
const servers = ref<TeamGitServer[]>([]);
const loading = ref(true);
const error = ref("");
const editing = ref<Credential | null | undefined>(undefined); // null: a new one

// The connection test of a saved credential (REQ-SRV-03, design §11.1).
const testing = ref<Credential | null>(null);
const repoPath = ref("");
const test = useInspection(team);

const serverNames = computed(() => Object.fromEntries(servers.value.map((s) => [s.id, s.name])));
// Without API integration only a repository listing can test it (ADR-0020).
const testNeedsRepo = computed(() => testing.value !== null && !testing.value.api_enabled);

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const [c, s] = await Promise.all([api.credentials(team), api.gitServers(team)]);
    credentials.value = c.items;
    servers.value = s.items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

function onSaved(): void {
  editing.value = undefined;
  void load();
}

function openTest(c: Credential): void {
  test.reset();
  repoPath.value = "";
  testing.value = c;
}

async function runTest(): Promise<void> {
  if (!testing.value) return;
  const out = await test.start({
    credential_id: testing.value.id,
    ...(repoPath.value.trim() ? { repo_path: repoPath.value.trim() } : {}),
  });
  if (out?.credential_updated) void load();
}

async function remove(c: Credential): Promise<void> {
  try {
    await ElMessageBox.confirm(t("credentials.deleteConfirm", { name: c.name }), t("app.confirm"), {
      type: "warning",
      confirmButtonText: t("app.delete"),
    });
  } catch {
    return;
  }
  try {
    await api.deleteCredential(team, c.id);
    ElMessage.success(t("credentials.deleted"));
    await load();
  } catch (exc) {
    ElMessage.error(errorText(exc));
  }
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("credentials.title") }}</h1>
      <div class="spacer" />
      <el-button v-if="session.can('maintainer')" type="primary" @click="editing = null">{{ t("credentials.add") }}</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon>
      <el-button size="small" @click="load">{{ t("app.retry") }}</el-button>
    </el-alert>
    <el-table v-loading="loading" :data="credentials" :empty-text="t('app.empty')">
      <el-table-column :label="t('credentials.name')" prop="name" min-width="160" />
      <el-table-column :label="t('jobEdit.server')" min-width="140">
        <template #default="{ row }">
          <span>{{ serverNames[row.git_server_id] ?? row.git_server_id }}</span>
          <el-tooltip v-if="!row.usable" :content="t('credentials.unusableHint')">
            <el-tag size="small" type="warning" class="tag">{{ t("credentials.unusable") }}</el-tag>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column :label="t('credentials.kind')" width="120">
        <template #default="{ row }">
          <div>{{ t(`enums.credentialKind.${row.kind}`) }}</div>
          <el-tooltip v-if="row.ssh_fingerprint" :content="row.ssh_public_key">
            <div class="mono fingerprint">{{ row.ssh_fingerprint }}</div>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column :label="t('credentials.status')" width="100">
        <template #default="{ row }">
          <el-tooltip v-if="row.last_error" :content="row.last_error">
            <el-tag size="small" :type="row.status === 'valid' ? 'warning' : 'danger'">{{ t(`enums.credentialStatus.${row.status}`) }}</el-tag>
          </el-tooltip>
          <el-tag v-else size="small" :type="row.status === 'valid' ? 'success' : row.status === 'invalid' ? 'danger' : 'info'">
            {{ t(`enums.credentialStatus.${row.status}`) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('credentials.expires')" width="170">
        <template #default="{ row }">
          <span>{{ row.expires_at ? utcDate(row.expires_at) : t("credentials.noExpiry") }}</span>
          <el-tag v-if="row.expiry_reminder_enabled && row.expires_at" size="small" type="info" class="tag">
            {{ t("credentials.reminderOn") }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('credentials.lastChecked')" width="170">
        <template #default="{ row }">{{ row.last_checked_at ? dateTime(row.last_checked_at) : t("app.never") }}</template>
      </el-table-column>
      <el-table-column v-if="session.can('maintainer')" :label="t('jobEdit.actions')" width="180" fixed="right">
        <template #default="{ row }">
          <el-button size="small" text type="primary" :disabled="!row.usable" @click="openTest(row as Credential)">{{ t("credentials.test") }}</el-button>
          <el-button size="small" text type="primary" @click="editing = row as Credential">{{ t("app.edit") }}</el-button>
          <el-button size="small" text type="danger" @click="remove(row as Credential)">{{ t("app.delete") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <CredentialDialog
      v-if="editing !== undefined"
      :team="team"
      :servers="servers"
      :credential="editing"
      @saved="onSaved"
      @close="editing = undefined"
    />

    <el-dialog :model-value="testing !== null" :title="t('credentials.testTitle', { name: testing?.name ?? '' })" width="520px" @close="testing = null">
      <el-form label-position="top" @submit.prevent="runTest">
        <el-form-item :label="t('credentials.testRepo')" :required="testNeedsRepo">
          <el-input v-model="repoPath" :placeholder="t('jobEdit.repoPlaceholder')" />
          <div class="help">{{ testNeedsRepo ? t("credentials.testRepoRequired") : t("credentials.testRepoApi") }}</div>
        </el-form-item>
      </el-form>
      <div v-if="test.running.value" class="help">{{ t("credentials.inspecting") }}</div>
      <el-alert v-else-if="test.error.value" :title="test.error.value" type="error" :closable="false" />
      <template v-else-if="test.result.value">
        <el-alert v-if="inspectionPassed(test.result.value)" type="success" :closable="false" :title="t('credentials.testOk')" />
        <el-alert v-else type="error" :closable="false" :title="inspectionProblem(test.result.value)" />
      </template>
      <template #footer>
        <el-button @click="testing = null">{{ t("app.close") }}</el-button>
        <el-button type="primary" :loading="test.running.value" :disabled="testNeedsRepo && !repoPath.trim()" @click="runTest">
          {{ t("credentials.testStart") }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.fingerprint {
  color: var(--el-text-color-secondary);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.tag {
  margin-left: 8px;
}
.help {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
</style>
