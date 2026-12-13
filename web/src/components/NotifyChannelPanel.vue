<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";

import { channelApi } from "@/api/channels";
import { api } from "@/api/endpoints";
import type { Job, NotifyChannel, NotifyEvent, Subscription } from "@/api/types";
import NotifyChannelDialog from "@/components/NotifyChannelDialog.vue";
import { dateTime } from "@/format";
import { errorText } from "@/i18n";
import { PLATFORM_EVENTS, TEAM_EVENTS } from "@/notify";

// The notification channels of a team, or of the platform with no team (REQ-NTF-01).
const props = defineProps<{ team: string | null; canEdit: boolean }>();
const { t } = useI18n();
const channelsApi = computed(() => channelApi(props.team));

const channels = ref<NotifyChannel[]>([]);
const jobs = ref<Job[]>([]);
const loading = ref(true);
const error = ref("");
const editing = ref<NotifyChannel | null | undefined>(undefined); // null: a new one
const testing = ref("");

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const team = props.team;
    const [c, j] = await Promise.all([channelsApi.value.list(), team === null ? null : api.jobs(team)]);
    channels.value = c.items;
    jobs.value = j?.items ?? [];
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

function subject(s: Subscription): string {
  if (props.team === null) return t("notify.allPlatform");
  if (s.job_id === null) return t("notify.allJobs");
  const name = s.job_name ?? s.job_id;
  return s.job_deleted ? `${name}（${t("notify.jobDeleted")}）` : name;
}

// The Server records "ok: …" or "failed, …: <reason>" (design §13.4).
function delivered(c: NotifyChannel): boolean {
  return c.last_delivery_result?.startsWith("ok") ?? false;
}

// In the order the dialog offers them, not as stored.
const ORDER: NotifyEvent[] = [...TEAM_EVENTS, ...PLATFORM_EVENTS];

function events(s: Subscription): string {
  return [...s.events]
    .sort((a, b) => ORDER.indexOf(a) - ORDER.indexOf(b))
    .map((e) => t(`enums.notifyEvent.${e}`))
    .join("、");
}

// A test message goes out at once, past the outbox (design §13.4).
async function sendTest(c: NotifyChannel): Promise<void> {
  testing.value = c.id;
  try {
    const out = await channelsApi.value.test(c.id);
    if (out.ok) ElMessage.success(t("notify.testOk"));
    else ElMessage.error(t("notify.testFailed", { error: out.error }));
  } catch (exc) {
    ElMessage.error(errorText(exc));
  } finally {
    testing.value = "";
  }
}

async function remove(c: NotifyChannel): Promise<void> {
  try {
    await ElMessageBox.confirm(t("notify.deleteConfirm", { name: c.name }), t("app.confirm"), {
      type: "warning",
      confirmButtonText: t("app.delete"),
    });
  } catch {
    return;
  }
  try {
    await channelsApi.value.remove(c.id);
    ElMessage.success(t("notify.deleted"));
    await load();
  } catch (exc) {
    ElMessage.error(errorText(exc));
  }
}

onMounted(load);
</script>

<template>
  <div>
    <div class="page-header">
      <slot name="title" />
      <div class="spacer" />
      <el-button v-if="canEdit" type="primary" @click="editing = null">{{ t("notify.add") }}</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon>
      <el-button size="small" @click="load">{{ t("app.retry") }}</el-button>
    </el-alert>
    <el-table v-loading="loading" :data="channels" :empty-text="t('notify.empty')">
      <el-table-column :label="t('notify.name')" min-width="140">
        <template #default="{ row }">
          <span>{{ row.name }}</span>
          <el-tag v-if="!row.enabled" size="small" type="info" class="tag">{{ t("notify.disabled") }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('notify.kind')" width="110">
        <template #default="{ row }">{{ t(`enums.channelKind.${row.kind}`) }}</template>
      </el-table-column>
      <el-table-column :label="t('notify.url')" min-width="180">
        <template #default="{ row }">
          <span class="mono">{{ row.url_hint }}</span>
          <el-tag v-if="row.has_secret" size="small" class="tag">{{ t("notify.signed") }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('notify.subscriptions')" min-width="240">
        <template #default="{ row }">
          <div v-for="(s, i) in row.subscriptions as Subscription[]" :key="i" class="line">
            {{ t("notify.subscriptionLine", { job: subject(s), events: events(s) }) }}
          </div>
          <span v-if="row.subscriptions.length === 0" class="muted">{{ t("notify.noSubscriptions") }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('notify.lastDelivery')" min-width="170">
        <template #default="{ row }">
          <template v-if="row.last_delivery_at">
            <el-tag size="small" :type="delivered(row as NotifyChannel) ? 'success' : 'danger'">
              {{ delivered(row as NotifyChannel) ? t("notify.deliveryOk") : t("notify.deliveryFailed") }}
            </el-tag>
            <span class="muted when">{{ dateTime(row.last_delivery_at) }}</span>
            <div v-if="!delivered(row as NotifyChannel)" class="muted error">{{ row.last_delivery_result }}</div>
          </template>
          <span v-else class="muted">{{ t("app.never") }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="canEdit" :label="t('jobEdit.actions')" width="230" fixed="right">
        <template #default="{ row }">
          <el-button size="small" text type="primary" :loading="testing === row.id" @click="sendTest(row as NotifyChannel)">
            {{ t("notify.test") }}
          </el-button>
          <el-button size="small" text type="primary" @click="editing = row as NotifyChannel">{{ t("app.edit") }}</el-button>
          <el-button size="small" text type="danger" @click="remove(row as NotifyChannel)">{{ t("app.delete") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <NotifyChannelDialog
      v-if="editing !== undefined"
      :team="team"
      :jobs="jobs"
      :channel="editing"
      @saved="onSaved"
      @close="editing = undefined"
    />
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.tag {
  margin-left: 8px;
}
.mono {
  font-family: var(--el-font-family-mono, monospace);
  font-size: 12px;
}
.line {
  line-height: 1.6;
}
.muted {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.when {
  margin-left: 8px;
}
.error {
  word-break: break-all;
}
</style>
