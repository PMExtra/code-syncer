<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";

const props = defineProps<{ kind: "runStatus" | "itemStatus" | "health"; value: string }>();
const { t, te } = useI18n();

type TagType = "success" | "warning" | "danger" | "info" | "primary";
const TYPES: Record<string, TagType> = {
  succeeded: "success",
  success: "success",
  healthy: "success",
  partial: "warning",
  skipped: "warning",
  failed: "danger",
  failing: "danger",
  running: "primary",
  queued: "info",
  pending: "info",
  planned: "info",
  canceled: "info",
  invalid: "info",
};

const label = computed(() => {
  const key = `enums.${props.kind}.${props.value}`;
  return te(key) ? t(key) : props.value;
});
</script>

<template>
  <el-tag :type="TYPES[value] ?? 'info'" size="small" disable-transitions>{{ label }}</el-tag>
</template>
