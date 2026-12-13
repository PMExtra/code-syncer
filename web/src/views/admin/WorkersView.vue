<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";

import { admin, type Worker, type Zone } from "@/api/admin";
import SecretOnceDialog from "@/components/SecretOnceDialog.vue";
import { attempt, confirmed } from "@/composables/confirm";
import { dateTime } from "@/format";
import { errorText } from "@/i18n";

// Workers, their zones and their state (REQ-UI-01, design §10.1). Tokens are shown once.
const { t } = useI18n();

const workers = ref<Worker[]>([]);
const zones = ref<Zone[]>([]);
const loading = ref(true);
const error = ref("");
const form = reactive({
  open: false,
  editing: null as Worker | null,
  name: "",
  zone_ids: [] as string[],
  max_concurrency: 4,
  status: "active" as Worker["status"],
  busy: false,
  error: "",
});
const token = ref<{ name: string; value: string } | null>(null);

const zoneNames = computed(() => Object.fromEntries(zones.value.map((z) => [z.id, z.name])));

function zonesText(w: Worker): string {
  if (w.all_zones) return t("admin.workers.allZones");
  return w.zones.map((id) => zoneNames.value[id] ?? id).join("、") || t("admin.workers.noZone");
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const [w, z] = await Promise.all([admin.workers(), admin.zones()]);
    workers.value = w.items;
    zones.value = z.items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

function openForm(worker: Worker | null): void {
  Object.assign(form, {
    open: true,
    editing: worker,
    name: worker?.name ?? "",
    zone_ids: [...(worker?.zones ?? [])],
    max_concurrency: worker?.max_concurrency ?? 4,
    status: worker?.status ?? "active",
    error: "",
  });
}

async function save(): Promise<void> {
  form.busy = true;
  form.error = "";
  try {
    if (form.editing) {
      const builtin = form.editing.builtin; // keeps its name and every zone
      await admin.updateWorker(form.editing.id, {
        ...(builtin ? {} : { name: form.name.trim(), zone_ids: form.zone_ids }),
        max_concurrency: form.max_concurrency,
        status: form.status,
      });
    } else {
      const out = await admin.createWorker({
        name: form.name.trim(),
        zone_ids: form.zone_ids,
        max_concurrency: form.max_concurrency,
      });
      token.value = { name: out.worker.name, value: out.token };
    }
    form.open = false;
    await load();
  } catch (exc) {
    form.error = errorText(exc);
  } finally {
    form.busy = false;
  }
}

async function rotate(worker: Worker): Promise<void> {
  if (!(await confirmed(t("admin.workers.rotateConfirm", { name: worker.name })))) return;
  await attempt(async () => {
    token.value = { name: worker.name, value: (await admin.rotateWorkerToken(worker.id)).token };
  });
}

async function remove(worker: Worker): Promise<void> {
  if (!(await confirmed(t("admin.workers.deleteConfirm", { name: worker.name }), t("app.delete")))) return;
  if (await attempt(() => admin.deleteWorker(worker.id), t("admin.deleted"))) await load();
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-workers") }}</h1>
      <div class="spacer" />
      <el-button @click="load">{{ t("admin.refresh") }}</el-button>
      <el-button type="primary" @click="openForm(null)">{{ t("admin.workers.add") }}</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-table v-loading="loading" :data="workers" :empty-text="t('app.empty')">
      <el-table-column :label="t('admin.workers.name')" min-width="150">
        <template #default="{ row }">
          <span>{{ row.name }}</span>
          <el-tag v-if="row.builtin" size="small" type="info" class="tag">{{ t("admin.workers.builtin") }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('admin.status')" width="150">
        <template #default="{ row }">
          <el-tag size="small" :type="row.online ? 'success' : 'info'">
            {{ row.online ? t("admin.workers.online") : t("admin.workers.offline") }}
          </el-tag>
          <el-tag v-if="row.status !== 'active'" size="small" type="warning" class="tag">{{ t(`enums.workerStatus.${row.status}`) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('admin.workers.zones')" min-width="160">
        <template #default="{ row }">{{ zonesText(row as Worker) }}</template>
      </el-table-column>
      <el-table-column :label="t('admin.workers.concurrency')" prop="max_concurrency" width="90" />
      <el-table-column :label="t('admin.workers.lastSeen')" width="170">
        <template #default="{ row }">{{ row.last_seen_at ? dateTime(row.last_seen_at) : t("app.never") }}</template>
      </el-table-column>
      <el-table-column :label="t('admin.workers.version')" width="110">
        <template #default="{ row }"><span class="mono">{{ row.version ?? "" }}</span></template>
      </el-table-column>
      <el-table-column :label="t('admin.workers.tls')" width="120">
        <template #default="{ row }"><span class="mono">{{ row.tls_verify ?? "" }}</span></template>
      </el-table-column>
      <el-table-column :label="t('jobEdit.actions')" width="270" fixed="right">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="openForm(row as Worker)">{{ t("app.edit") }}</el-button>
          <el-button v-if="!row.builtin" size="small" text type="primary" @click="rotate(row as Worker)">{{ t("admin.workers.rotate") }}</el-button>
          <el-button v-if="!row.builtin" size="small" text type="danger" @click="remove(row as Worker)">{{ t("app.delete") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="form.open" :title="form.editing ? t('admin.workers.editTitle') : t('admin.workers.add')" width="520px">
      <el-form label-width="100px" @submit.prevent="save">
        <el-form-item :label="t('admin.workers.name')" required>
          <el-input v-model="form.name" maxlength="100" :disabled="form.editing?.builtin" />
        </el-form-item>
        <el-form-item :label="t('admin.workers.zones')">
          <el-select v-if="!form.editing?.builtin" v-model="form.zone_ids" multiple class="wide" :placeholder="t('admin.workers.noZone')">
            <el-option v-for="z in zones" :key="z.id" :label="z.name" :value="z.id" />
          </el-select>
          <span v-else>{{ t("admin.workers.allZones") }}</span>
        </el-form-item>
        <el-form-item :label="t('admin.workers.concurrency')">
          <el-input-number v-model="form.max_concurrency" :min="1" :max="64" />
        </el-form-item>
        <el-form-item v-if="form.editing" :label="t('admin.status')">
          <el-select v-model="form.status">
            <el-option v-for="s in ['active', 'paused', 'disabled']" :key="s" :label="t(`enums.workerStatus.${s}`)" :value="s" />
          </el-select>
        </el-form-item>
        <el-alert v-if="form.error" :title="form.error" type="error" :closable="false" />
      </el-form>
      <template #footer>
        <el-button @click="form.open = false">{{ t("app.cancel") }}</el-button>
        <el-button type="primary" :loading="form.busy" :disabled="!form.name.trim()" @click="save">{{ t("app.save") }}</el-button>
      </template>
    </el-dialog>

    <SecretOnceDialog
      :title="t('admin.workers.tokenTitle', { name: token?.name ?? '' })"
      :note="t('admin.workers.tokenOnce')"
      :secret="token?.value ?? null"
      @close="token = null"
    />
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.tag {
  margin-left: 4px;
}
.wide {
  width: 100%;
}
</style>
