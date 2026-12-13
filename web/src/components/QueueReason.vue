<script setup lang="ts">
import { useI18n } from "vue-i18n";

import type { QueueReason } from "@/api/types";

// Why a queued run waits (REQ-EXE-04, design §10.5).
defineProps<{ reason: QueueReason | null | undefined }>();
const { t } = useI18n();
</script>

<template>
  <span v-if="reason" class="queue-reason" :class="{ warn: reason === 'no_worker' }">
    {{ t(`enums.queueReason.${reason}`) }}
  </span>
</template>

<style scoped>
.queue-reason {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.4;
}
.warn {
  color: var(--el-color-warning);
}
</style>
