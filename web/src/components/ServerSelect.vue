<script setup lang="ts">
import { useI18n } from "vue-i18n";

import type { TeamGitServer } from "@/api/types";

// Servers below the access needed stay listed but disabled (UX-SRV-01).
const props = defineProps<{ servers: TeamGitServer[]; need: "read" | "write"; disabled?: boolean }>();
const model = defineModel<string>({ required: true });
const { t } = useI18n();

function hint(server: TeamGitServer): string {
  if (server.access === "visible") return t("servers.requestAccess");
  if (props.need === "write" && server.access === "read") return t("servers.readOnly");
  return "";
}
</script>

<template>
  <el-select v-model="model" :disabled="disabled" :placeholder="t('servers.choose')" filterable>
    <el-option
      v-for="s in servers"
      :key="s.id"
      :label="s.name"
      :value="s.id"
      :disabled="hint(s) !== ''"
    >
      <span>{{ s.name }}</span>
      <span class="hint">{{ hint(s) || t(`enums.access.${s.access}`) }}</span>
    </el-option>
  </el-select>
</template>

<style scoped>
.hint {
  float: right;
  margin-left: 16px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
</style>
