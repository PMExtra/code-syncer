<script setup lang="ts">
import { useI18n } from "vue-i18n";

// A secret the Server keeps only as a digest: shown this once (webhook secrets, passwords, worker tokens).
defineProps<{ title: string; note: string; secret: string | null }>();
const emit = defineEmits<{ close: [] }>();
const { t } = useI18n();
</script>

<template>
  <el-dialog :model-value="secret !== null" :title="title" width="520px" @close="emit('close')">
    <el-alert type="warning" :closable="false" :title="note" class="note" />
    <el-input :model-value="secret ?? ''" readonly class="mono" />
    <template #footer>
      <el-button type="primary" @click="emit('close')">{{ t("secret.done") }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.note {
  margin-bottom: 12px;
}
</style>
