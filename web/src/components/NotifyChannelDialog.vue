<script setup lang="ts">
import { ElMessage } from "element-plus";
import { computed, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";

import { channelApi } from "@/api/channels";
import type { ChannelKind, Job, NotifyChannel, NotifyChannelUpdate, NotifyEvent, SubscriptionInput } from "@/api/types";
import { errorText } from "@/i18n";
import { CHANNEL_KINDS, eventsFor, PLATFORM_EVENTS, SIGNED_KINDS } from "@/notify";

// Create a notification channel, or change one (REQ-NTF-01, design §13.3). With no team,
// a platform channel: one subscription, of platform events.
const props = defineProps<{ team: string | null; jobs: Job[]; channel: NotifyChannel | null }>();
const emit = defineEmits<{ saved: [NotifyChannel]; close: [] }>();
const { t } = useI18n();

// "*" stands for every job: the select shows null and "" as no choice.
const ALL = "*";

interface Row {
  job_id: string;
  job_name: string | null;
  job_deleted: boolean;
  events: NotifyEvent[];
}

const platform = props.team === null;
const channels = channelApi(props.team);
const editing = props.channel !== null;
const savedRows = (props.channel?.subscriptions ?? []).map((s) => ({ ...s, job_id: s.job_id ?? ALL, events: [...s.events] }));
const form = reactive({
  name: props.channel?.name ?? "",
  kind: (props.channel?.kind ?? "webhook") as ChannelKind,
  // The URL and the secret are never shown again: blank keeps them (design §13.3).
  url: "",
  secret: "",
  clearSecret: false,
  enabled: props.channel?.enabled ?? true,
  rows: (editing
    ? savedRows
    : [
        {
          job_id: ALL,
          job_name: null,
          job_deleted: false,
          events: platform ? [...PLATFORM_EVENTS] : ["run_failed", "run_recovered"],
        },
      ]) as Row[],
});
const saving = ref(false);
const error = ref("");

// Spelled out so that every message key is seen to be used.
const urlHint = computed(
  () =>
    ({
      webhook: t("notify.urlHint.webhook"),
      wecom: t("notify.urlHint.wecom"),
      dingtalk: t("notify.urlHint.dingtalk"),
      feishu: t("notify.urlHint.feishu"),
    })[form.kind],
);
const secretHint = computed(
  () =>
    ({
      webhook: t("notify.secretHint.webhook"),
      wecom: "",
      dingtalk: t("notify.secretHint.dingtalk"),
      feishu: t("notify.secretHint.feishu"),
    })[form.kind],
);
const signed = computed(() => SIGNED_KINDS.includes(form.kind));
// A deleted job cannot be subscribed again: such rows go when saved.
const kept = computed(() => form.rows.filter((r) => !r.job_deleted));
const hasDeleted = computed(() => form.rows.some((r) => r.job_deleted));
function choices(row: Row): NotifyEvent[] {
  return eventsFor(platform ? "platform" : row.job_id === ALL);
}
const incomplete = computed(() =>
  form.rows.some((r) => !r.job_deleted && !r.events.some((e) => choices(r).includes(e))),
);
const subscriptions = computed<SubscriptionInput[]>(() => kept.value.map((r) => ({
    job_id: r.job_id === ALL ? null : r.job_id,
    // Credential events have no job: a row moved off the whole team drops them.
    events: r.events.filter((e) => choices(r).includes(e)),
  })),
);
const canSave = computed(
  () => form.name.trim() !== "" && (editing || form.url.trim() !== "") && !incomplete.value && !saving.value,
);

function taken(jobId: string, row: Row): boolean {
  return form.rows.some((r) => r !== row && r.job_id === jobId);
}

function addRow(): void {
  const free = [ALL, ...props.jobs.map((j) => j.id)].find((id) => !form.rows.some((r) => r.job_id === id));
  const events: NotifyEvent[] = platform ? [...PLATFORM_EVENTS] : ["run_failed"];
  form.rows.push({ job_id: free ?? ALL, job_name: null, job_deleted: false, events });
}

function same(a: SubscriptionInput[], b: SubscriptionInput[]): boolean {
  const key = (s: SubscriptionInput[]) => JSON.stringify(s.map((x) => [x.job_id, [...x.events].sort()]));
  return key(a) === key(b);
}

async function save(): Promise<void> {
  if (!canSave.value) return;
  saving.value = true;
  error.value = "";
  try {
    let saved: NotifyChannel;
    const secret = signed.value && form.secret ? { secret: form.secret } : {};
    if (props.channel) {
      const body: NotifyChannelUpdate = { ...secret };
      if (form.name.trim() !== props.channel.name) body.name = form.name.trim();
      if (form.enabled !== props.channel.enabled) body.enabled = form.enabled;
      if (form.url.trim()) body.url = form.url.trim();
      if (form.clearSecret && !form.secret) body.clear_secret = true;
      const before = props.channel.subscriptions.map((s) => ({ job_id: s.job_id, events: s.events }));
      if (!same(subscriptions.value, before)) body.subscriptions = subscriptions.value;
      saved = await channels.update(props.channel.id, body);
    } else {
      saved = await channels.create({
        name: form.name.trim(),
        kind: form.kind,
        url: form.url.trim(),
        enabled: form.enabled,
        subscriptions: subscriptions.value,
        ...secret,
      });
    }
    ElMessage.success(t("notify.saved"));
    emit("saved", saved);
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="true"
    :title="editing ? t('notify.editTitle') : t('notify.newTitle')"
    width="820px"
    :close-on-click-modal="false"
    @close="emit('close')"
  >
    <el-form label-width="100px" @submit.prevent="save">
      <el-form-item :label="t('notify.kind')">
        <el-radio-group v-model="form.kind" :disabled="editing">
          <el-radio v-for="k in CHANNEL_KINDS" :key="k" :value="k">{{ t(`enums.channelKind.${k}`) }}</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item :label="t('notify.name')" required>
        <el-input v-model="form.name" maxlength="100" class="wide" />
      </el-form-item>
      <el-form-item :label="t('notify.url')" :required="!editing">
        <el-input
          v-model="form.url"
          type="password"
          show-password
          autocomplete="off"
          maxlength="2000"
          class="wide"
          :placeholder="editing ? t('notify.keepUrl', { hint: channel?.url_hint ?? '' }) : urlHint"
        />
        <div class="help">{{ t("notify.urlSecret") }}</div>
      </el-form-item>
      <el-form-item v-if="signed" :label="t('notify.secret')">
        <el-input
          v-model="form.secret"
          type="password"
          show-password
          autocomplete="off"
          maxlength="200"
          class="wide"
          :disabled="form.clearSecret"
          :placeholder="channel?.has_secret ? t('notify.keepSecret') : t('notify.noSecret')"
        />
        <el-checkbox v-if="channel?.has_secret" v-model="form.clearSecret">{{ t("notify.clearSecret") }}</el-checkbox>
        <div class="help">{{ secretHint }}</div>
      </el-form-item>
      <el-form-item :label="t('notify.enabled')">
        <el-switch v-model="form.enabled" />
      </el-form-item>
      <el-form-item :label="t('notify.subscriptions')">
        <div class="subs">
          <div v-for="(row, i) in form.rows" :key="i" class="sub">
            <span v-if="platform" class="job">{{ t("notify.allPlatform") }}</span>
            <el-select
              v-else-if="!row.job_deleted"
              v-model="row.job_id"
              class="job"
              :aria-label="t('notify.job')"
            >
              <el-option :value="ALL" :label="t('notify.allJobs')" :disabled="taken(ALL, row)" />
              <el-option v-for="j in jobs" :key="j.id" :value="j.id" :label="j.name" :disabled="taken(j.id, row)" />
            </el-select>
            <span v-else class="job deleted">
              {{ row.job_name ?? row.job_id }}
              <el-tag size="small" type="info">{{ t("notify.jobDeleted") }}</el-tag>
            </span>
            <el-checkbox-group v-model="row.events" :disabled="row.job_deleted">
              <el-checkbox v-for="e in choices(row)" :key="e" :value="e">{{ t(`enums.notifyEvent.${e}`) }}</el-checkbox>
            </el-checkbox-group>
            <el-button text type="danger" size="small" @click="form.rows.splice(i, 1)">{{ t("app.delete") }}</el-button>
          </div>
          <el-button
            v-if="!platform || form.rows.length === 0"
            size="small"
            :disabled="form.rows.length > jobs.length"
            @click="addRow"
          >
            {{ t("notify.addSubscription") }}
          </el-button>
          <div v-if="incomplete" class="bad">{{ t("notify.needEvents") }}</div>
          <div v-if="!platform" class="help">{{ t("notify.teamOnlyEvents") }}</div>
          <div v-if="hasDeleted" class="help">{{ t("notify.deletedJobsGo") }}</div>
          <div v-if="form.rows.length === 0" class="help">{{ t("notify.noSubscriptions") }}</div>
        </div>
      </el-form-item>
    </el-form>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <template #footer>
      <el-button @click="emit('close')">{{ t("app.cancel") }}</el-button>
      <el-button type="primary" :loading="saving" :disabled="!canSave" @click="save">{{ t("app.save") }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.wide {
  width: 100%;
}
.help {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
  width: 100%;
}
.bad {
  color: var(--el-color-danger);
  font-size: 12px;
}
.subs {
  width: 100%;
}
.sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding-bottom: 8px;
}
.job {
  width: 180px;
}
.deleted {
  color: var(--el-text-color-secondary);
}
</style>
