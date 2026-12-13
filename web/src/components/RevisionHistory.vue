<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useI18n } from "vue-i18n";

import { api } from "@/api/endpoints";
import type { Revision, RevisionDetail } from "@/api/types";
import { lineDiff, snapshotLines, withContext, type NameLookup } from "@/diff";
import { dateTime } from "@/format";
import { errorText } from "@/i18n";

// Configuration history and the change between two revisions (REQ-AUD-05, design §14.1).
const props = defineProps<{
  team: string;
  jobId: string;
  names: NameLookup;
  users: Record<string, string>;
}>();
const { t } = useI18n();

const revisions = ref<Revision[]>([]);
const error = ref("");
const loading = ref(true);
const from = ref<number | null>(null);
const to = ref<number | null>(null);
const snapshots = ref<Record<number, RevisionDetail>>({});
const diffError = ref("");
const allLines = ref(false);

async function snapshot(number: number): Promise<RevisionDetail> {
  snapshots.value[number] ??= await api.revision(props.team, props.jobId, number);
  return snapshots.value[number];
}

const rows = computed(() => {
  const a = from.value === null ? undefined : snapshots.value[from.value];
  const b = to.value === null ? undefined : snapshots.value[to.value];
  if (!b) return [];
  const ops = lineDiff(a ? snapshotLines(a.snapshot, props.names) : [], snapshotLines(b.snapshot, props.names));
  return allLines.value ? ops : withContext(ops);
});

async function loadPair(): Promise<void> {
  diffError.value = "";
  try {
    await Promise.all([from.value, to.value].filter((n): n is number => n !== null).map(snapshot));
  } catch (exc) {
    diffError.value = errorText(exc);
  }
}

function author(rev: Revision): string | null {
  return rev.created_by && (props.users[rev.created_by] ?? rev.created_by);
}

function compare(number: number): void {
  to.value = number;
  const older = revisions.value.find((r) => r.number < number);
  from.value = older?.number ?? null;
}

watch([from, to], loadPair);

onMounted(async () => {
  try {
    revisions.value = (await api.revisions(props.team, props.jobId)).items;
    const latest = revisions.value[0];
    if (latest) compare(latest.number);
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
});
</script>

<template>
  <div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-table v-loading="loading" :data="revisions" size="small" :empty-text="t('app.empty')" class="block">
      <el-table-column :label="t('revisions.number')" width="90" prop="number" />
      <el-table-column :label="t('revisions.createdAt')" width="180">
        <template #default="{ row }">{{ dateTime(row.created_at) }}</template>
      </el-table-column>
      <el-table-column :label="t('revisions.createdBy')" min-width="140">
        <template #default="{ row }">{{ author(row as Revision) }}</template>
      </el-table-column>
      <el-table-column :label="t('revisions.hash')" width="120">
        <template #default="{ row }"><span class="mono">{{ row.content_hash.slice(0, 10) }}</span></template>
      </el-table-column>
      <el-table-column width="120">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="compare(row.number)">{{ t("revisions.showChange") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <template v-if="revisions.length">
      <el-form inline size="small">
        <el-form-item :label="t('revisions.from')">
          <el-select v-model="from" clearable :placeholder="t('revisions.nothing')" class="pick">
            <el-option v-for="r in revisions" :key="r.number" :label="String(r.number)" :value="r.number" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('revisions.to')">
          <el-select v-model="to" class="pick">
            <el-option v-for="r in revisions" :key="r.number" :label="String(r.number)" :value="r.number" />
          </el-select>
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="allLines">{{ t("revisions.allLines") }}</el-checkbox>
        </el-form-item>
      </el-form>
      <el-alert v-if="diffError" :title="diffError" type="error" :closable="false" />
      <pre class="diff mono"><template v-for="(row, i) in rows" :key="i"><span v-if="row.kind === 'gap'" class="gap">{{ t("revisions.hidden", { n: row.count }) }}</span><span v-else :class="row.kind">{{ row.kind === "added" ? "+ " : row.kind === "removed" ? "- " : "  " }}{{ row.text }}</span>
</template></pre>
    </template>
  </div>
</template>

<style scoped>
.block {
  margin-bottom: 16px;
}
.pick {
  width: 100px;
}
.diff {
  max-height: 600px;
  overflow: auto;
  padding: 12px;
  background: var(--el-fill-color-light);
  white-space: pre-wrap;
}
.added {
  background: var(--el-color-success-light-8);
}
.removed {
  background: var(--el-color-danger-light-8);
}
.gap {
  color: var(--el-text-color-secondary);
}
</style>
