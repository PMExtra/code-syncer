<script setup lang="ts">
import { onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";

import { api } from "@/api/endpoints";
import RunTable from "@/components/RunTable.vue";
import { usePaged } from "@/composables/paged";

const { t } = useI18n();
const team = String(useRoute().params.team);

const jobNames = ref<Record<string, string>>({});
const runs = usePaged((cursor) => api.runs(team, { cursor }));

onMounted(async () => {
  void runs.reload();
  try {
    jobNames.value = Object.fromEntries((await api.jobs(team)).items.map((j) => [j.id, j.name]));
  } catch {
    // names are a convenience: the runs still show
  }
});
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("runs.title") }}</h1>
    </div>
    <el-alert v-if="runs.error.value" :title="runs.error.value" type="error" :closable="false" show-icon />
    <div v-loading="runs.loading.value && runs.items.value.length === 0">
      <RunTable :runs="runs.items.value" :team="team" :job-names="jobNames" />
    </div>
    <div v-if="runs.cursor.value" class="load-more">
      <el-button :loading="runs.loading.value" @click="runs.more">{{ t("app.loadMore") }}</el-button>
    </div>
  </div>
</template>
