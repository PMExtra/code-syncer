<script setup lang="ts">
import { ElMessageBox } from "element-plus";
import { onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Webhook, WebhookSecret } from "@/api/types";
import { dateTime } from "@/format";
import { errorText } from "@/i18n";

// A job's webhook (REQ-TRG-03, design §9.6). The secret is shown once, right after it is made.
const props = defineProps<{ team: string; jobId: string; canEdit: boolean; supported: boolean }>();
const { t } = useI18n();

const webhook = ref<Webhook | null>(null);
const loading = ref(true);
const busy = ref(false);
const error = ref("");
const secret = ref<string | null>(null);

// Without a configured server_url the Server gives a path; this browser's origin is the best guess.
const fullUrl = (url: string) => (url.startsWith("/") ? `${location.origin}${url}` : url);

function accept(value: Webhook | WebhookSecret): void {
  webhook.value = value;
  if ("secret" in value) secret.value = value.secret;
}

async function act(action: () => Promise<void>): Promise<void> {
  busy.value = true;
  error.value = "";
  try {
    await action();
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    busy.value = false;
  }
}

const create = () => act(async () => accept(await api.saveWebhook(props.team, props.jobId, true)));
const toggle = (enabled: boolean) => act(async () => accept(await api.saveWebhook(props.team, props.jobId, enabled)));

async function confirmed(message: string): Promise<boolean> {
  try {
    await ElMessageBox.confirm(message, t("app.confirm"), { type: "warning" });
    return true;
  } catch {
    return false;
  }
}

async function rotate(): Promise<void> {
  if (await confirmed(t("webhook.rotateConfirm"))) {
    await act(async () => accept(await api.rotateWebhookSecret(props.team, props.jobId)));
  }
}

async function remove(): Promise<void> {
  if (await confirmed(t("webhook.deleteConfirm"))) {
    await act(async () => {
      await api.deleteWebhook(props.team, props.jobId);
      webhook.value = null;
    });
  }
}

onMounted(async () => {
  try {
    webhook.value = await api.webhook(props.team, props.jobId);
  } catch (exc) {
    if (!(exc instanceof ApiError && exc.status === 404)) error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
});
</script>

<template>
  <div v-loading="loading">
    <el-alert v-if="error" :title="error" type="error" :closable="false" class="block" />
    <template v-if="webhook">
      <el-descriptions :column="2" border size="small" class="block">
        <el-descriptions-item :label="t('webhook.url')" :span="2">
          <span class="mono">{{ fullUrl(webhook.url) }}</span>
          <div v-if="webhook.url.startsWith('/')" class="hint">{{ t("webhook.originHint") }}</div>
        </el-descriptions-item>
        <el-descriptions-item :label="t('webhook.provider')">{{ webhook.provider }}</el-descriptions-item>
        <el-descriptions-item :label="t('webhook.enabled')">
          <el-switch :model-value="webhook.enabled" :disabled="!canEdit || busy" @update:model-value="(v: string | number | boolean) => toggle(Boolean(v))" />
        </el-descriptions-item>
        <el-descriptions-item :label="t('webhook.lastDelivery')">
          {{ webhook.last_delivery_at ? dateTime(webhook.last_delivery_at) : t("app.never") }}
        </el-descriptions-item>
        <el-descriptions-item :label="t('webhook.lastResult')">{{ webhook.last_delivery_result ?? "" }}</el-descriptions-item>
      </el-descriptions>
      <div v-if="canEdit" class="actions">
        <el-button :loading="busy" @click="rotate">{{ t("webhook.rotate") }}</el-button>
        <el-button type="danger" plain :loading="busy" @click="remove">{{ t("webhook.delete") }}</el-button>
      </div>
    </template>
    <el-empty v-else-if="!loading" :description="supported ? t('webhook.none') : t('webhook.unsupported')">
      <el-button v-if="canEdit && supported" type="primary" :loading="busy" @click="create">{{ t("webhook.create") }}</el-button>
    </el-empty>

    <el-dialog :model-value="secret !== null" :title="t('webhook.secretTitle')" width="520px" @close="secret = null">
      <el-alert type="warning" :closable="false" :title="t('webhook.secretOnce')" class="block" />
      <el-input :model-value="secret ?? ''" readonly class="mono" />
      <template #footer>
        <el-button type="primary" @click="secret = null">{{ t("webhook.secretDone") }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.block {
  margin-bottom: 12px;
}
.hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.actions {
  display: flex;
  gap: 12px;
}
</style>
