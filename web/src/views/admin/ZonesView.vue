<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";

import { flowCell } from "@/admin";
import { admin, type FlowPolicy, type Zone } from "@/api/admin";
import { attempt, confirmed } from "@/composables/confirm";
import { errorText } from "@/i18n";

// Network zones and the flow policy between them (REQ-ZONE-01, design §5.3).
const { t } = useI18n();

const zones = ref<Zone[]>([]);
const policies = ref<FlowPolicy[]>([]);
const loading = ref(true);
const error = ref("");
const form = reactive({ open: false, editing: null as Zone | null, name: "", description: "", busy: false, error: "" });
const DEFAULT = "default"; // no policy: the rule of design §5.3 applies

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const [z, p] = await Promise.all([admin.zones(), admin.flowPolicies()]);
    zones.value = z.items;
    policies.value = p.items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

function openForm(zone: Zone | null): void {
  Object.assign(form, { open: true, editing: zone, name: zone?.name ?? "", description: zone?.description ?? "", error: "" });
}

async function save(): Promise<void> {
  form.busy = true;
  form.error = "";
  try {
    if (form.editing) await admin.updateZone(form.editing.id, form.name.trim(), form.description);
    else await admin.createZone(form.name.trim(), form.description);
    form.open = false;
    await load();
  } catch (exc) {
    form.error = errorText(exc);
  } finally {
    form.busy = false;
  }
}

async function remove(zone: Zone): Promise<void> {
  if (!(await confirmed(t("admin.zones.deleteConfirm", { name: zone.name }), t("app.delete")))) return;
  if (await attempt(() => admin.deleteZone(zone.id), t("admin.deleted"))) await load();
}

async function setFlow(source: Zone, target: Zone, value: string): Promise<void> {
  const cell = flowCell(policies.value, source.id, target.id);
  if ((cell.policy ?? DEFAULT) === value) return;
  await attempt(async () => {
    if (value === DEFAULT) {
      if (cell.id) await admin.removeFlowPolicy(cell.id);
    } else {
      await admin.setFlowPolicy(source.id, target.id, value as "allow" | "deny");
    }
  }, t("admin.saved"));
  await attempt(async () => {
    policies.value = (await admin.flowPolicies()).items;
  });
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-zones") }}</h1>
      <div class="spacer" />
      <el-button type="primary" @click="openForm(null)">{{ t("admin.zones.add") }}</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-table v-loading="loading" :data="zones" :empty-text="t('app.empty')" class="block">
      <el-table-column :label="t('admin.zones.name')" prop="name" width="200" />
      <el-table-column :label="t('admin.zones.description')" prop="description" min-width="240" />
      <el-table-column :label="t('jobEdit.actions')" width="160" fixed="right">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="openForm(row as Zone)">{{ t("app.edit") }}</el-button>
          <el-button size="small" text type="danger" @click="remove(row as Zone)">{{ t("app.delete") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <h3>{{ t("admin.zones.flows") }}</h3>
    <p class="help">{{ t("admin.zones.flowsHint") }}</p>
    <el-table v-if="zones.length" :data="zones" size="small" border>
      <el-table-column :label="t('admin.zones.sourceTarget')" prop="name" width="180" fixed />
      <el-table-column v-for="target in zones" :key="target.id" :label="target.name" min-width="170">
        <template #default="{ row: source }">
          <el-select
            :model-value="flowCell(policies, source.id, target.id).policy ?? DEFAULT"
            size="small"
            :class="flowCell(policies, source.id, target.id).effective"
            @update:model-value="(v: string) => setFlow(source as Zone, target, v)"
          >
            <el-option
              :value="DEFAULT"
              :label="t('admin.zones.default', { policy: t(`enums.flow.${source.id === target.id ? 'allow' : 'deny'}`) })"
            />
            <el-option value="allow" :label="t('enums.flow.allow')" />
            <el-option value="deny" :label="t('enums.flow.deny')" />
          </el-select>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="form.open" :title="form.editing ? t('admin.zones.editTitle') : t('admin.zones.add')" width="460px">
      <el-form label-width="80px" @submit.prevent="save">
        <el-form-item :label="t('admin.zones.name')" required>
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item :label="t('admin.zones.description')">
          <el-input v-model="form.description" type="textarea" />
        </el-form-item>
        <el-alert v-if="form.error" :title="form.error" type="error" :closable="false" />
      </el-form>
      <template #footer>
        <el-button @click="form.open = false">{{ t("app.cancel") }}</el-button>
        <el-button type="primary" :loading="form.busy" :disabled="!form.name.trim()" @click="save">{{ t("app.save") }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.block {
  margin-bottom: 16px;
}
.help {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.allow :deep(.el-select__wrapper) {
  background: var(--el-color-success-light-9);
}
.deny :deep(.el-select__wrapper) {
  background: var(--el-color-danger-light-9);
}
</style>
