<script setup lang="ts">
import { reactive, watch } from "vue";
import { useI18n } from "vue-i18n";

import type { AuditQuery } from "@/api/endpoints";
import type { AuditLog, Page } from "@/api/types";
import { usePaged } from "@/composables/paged";
import { dateTime, exclusiveEnd } from "@/format";

// Operation audit records with filters (REQ-AUD-04), for one team or for the platform.
const props = defineProps<{
  fetch: (query: AuditQuery) => Promise<Page<AuditLog>>;
  actions: string[];
  teams?: Record<string, string>; // team id → name, to show which team a record is about
}>();
const { t, te } = useI18n();

// A range of whole days by default: the end date counts up to its last second.
const DAY: [Date, Date] = [new Date(2000, 0, 1, 0, 0, 0), new Date(2000, 0, 1, 23, 59, 59)];

const filter = reactive({ action: "", range: null as [string, string] | null });

const logs = usePaged((cursor) =>
  props.fetch({
    action: filter.action || undefined,
    since: filter.range?.[0],
    until: exclusiveEnd(filter.range?.[1]),
    cursor,
  }),
);

// Codes contain dots, which vue-i18n would read as nesting: the keys use "_" instead.
function label(group: string, code: string): string {
  const key = `enums.${group}.${code.replaceAll(".", "_")}`;
  return te(key) ? t(key) : code;
}

function json(value: unknown): string {
  return value == null ? "" : JSON.stringify(value, null, 2);
}

watch(filter, () => void logs.reload(), { deep: true, immediate: true });
defineExpose({ reload: logs.reload });
</script>

<template>
  <div>
    <el-form inline size="small">
      <slot name="filters" />
      <el-form-item :label="t('audit.action')">
        <el-select v-model="filter.action" clearable :placeholder="t('audit.allActions')" class="action">
          <el-option v-for="a in actions" :key="a" :label="label('auditAction', a)" :value="a" />
        </el-select>
      </el-form-item>
      <el-form-item :label="t('audit.time')">
        <el-date-picker
          v-model="filter.range"
          type="datetimerange"
          value-format="YYYY-MM-DDTHH:mm:ssZ"
          :default-time="DAY"
          :start-placeholder="t('audit.since')"
          :end-placeholder="t('audit.until')"
        />
      </el-form-item>
    </el-form>
    <el-alert v-if="logs.error.value" :title="logs.error.value" type="error" :closable="false" />
    <el-table v-loading="logs.loading.value" :data="logs.items.value" size="small" row-key="id" :empty-text="t('app.empty')">
      <el-table-column type="expand">
        <template #default="{ row }">
          <div class="change">
            <div>
              <h4>{{ t("audit.before") }}</h4>
              <pre class="mono">{{ json(row.before) }}</pre>
            </div>
            <div>
              <h4>{{ t("audit.after") }}</h4>
              <pre class="mono">{{ json(row.after) }}</pre>
            </div>
          </div>
        </template>
      </el-table-column>
      <el-table-column :label="t('audit.time')" width="180">
        <template #default="{ row }">{{ dateTime(row.created_at) }}</template>
      </el-table-column>
      <el-table-column v-if="teams" :label="t('audit.team')" width="120">
        <template #default="{ row }">{{ row.team_id ? (teams[row.team_id] ?? row.team_id) : t("audit.platform") }}</template>
      </el-table-column>
      <el-table-column :label="t('audit.actor')" width="140">
        <template #default="{ row }">{{ row.actor ?? t("audit.system") }}</template>
      </el-table-column>
      <el-table-column :label="t('audit.action')" width="180">
        <template #default="{ row }">{{ label("auditAction", row.action) }}</template>
      </el-table-column>
      <el-table-column :label="t('audit.object')" min-width="240">
        <template #default="{ row }">
          <span>{{ label("objectType", row.object_type) }}</span>
          <span class="mono id">{{ row.object_id ?? "" }}</span>
        </template>
      </el-table-column>
    </el-table>
    <div v-if="logs.cursor.value" class="load-more">
      <el-button :loading="logs.loading.value" @click="logs.more">{{ t("app.loadMore") }}</el-button>
    </div>
  </div>
</template>

<style scoped>
.action {
  width: 200px;
}
.change {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
  padding: 0 16px;
}
.change pre {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-all;
}
.id {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
}
</style>
