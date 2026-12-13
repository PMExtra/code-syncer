<script setup lang="ts">
import { ElMessage } from "element-plus";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";

import { admin } from "@/api/admin";
import NotifyChannelPanel from "@/components/NotifyChannelPanel.vue";
import { errorText } from "@/i18n";
import { parseHosts } from "@/notify";

// The hosts notification URLs may point to (REQ-NTF-03, ADR-0021), and the platform
// channels (design §13.3).
const { t } = useI18n();

const text = ref("");
const saved = ref<string[]>([]);
const loading = ref(true);
const saving = ref(false);
const error = ref("");

const hosts = computed(() => parseHosts(text.value));
const changed = computed(() => JSON.stringify([...hosts.value].sort()) !== JSON.stringify(saved.value));

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    saved.value = (await admin.notifySettings()).allowed_hosts;
    text.value = saved.value.join("\n");
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

async function save(): Promise<void> {
  saving.value = true;
  error.value = "";
  try {
    saved.value = (await admin.saveNotifySettings({ allowed_hosts: hosts.value })).allowed_hosts;
    text.value = saved.value.join("\n");
    ElMessage.success(t("admin.saved"));
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    saving.value = false;
  }
}

onMounted(load);
</script>

<template>
  <div v-loading="loading" class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-notify") }}</h1>
    </div>
    <h2>{{ t("admin.notify.hosts") }}</h2>
    <el-form label-position="top" class="form" @submit.prevent="save">
      <el-form-item :label="t('admin.notify.allowedHosts')">
        <el-input v-model="text" type="textarea" :rows="8" :placeholder="t('admin.notify.placeholder')" />
        <div class="help">{{ t("admin.notify.hint") }}</div>
        <el-alert
          v-if="!loading && hosts.length === 0"
          type="warning"
          :closable="false"
          :title="t('admin.notify.unrestricted')"
          class="note"
        />
      </el-form-item>
    </el-form>
    <el-alert v-if="error" :title="error" type="error" :closable="false" class="note" />
    <el-button type="primary" :loading="saving" :disabled="!changed || loading" @click="save">{{ t("app.save") }}</el-button>

    <NotifyChannelPanel :team="null" :can-edit="true" class="channels">
      <template #title>
        <div>
          <h2>{{ t("admin.notify.channels") }}</h2>
          <div class="help">{{ t("admin.notify.channelsHint") }}</div>
        </div>
      </template>
    </NotifyChannelPanel>
  </div>
</template>

<style scoped>
h2 {
  margin: 0 0 8px;
  font-size: 16px;
  font-weight: 600;
}
.channels {
  margin-top: 32px;
}
.form {
  max-width: 640px;
}
.help {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
}
.note {
  margin-top: 8px;
  margin-bottom: 8px;
}
</style>
