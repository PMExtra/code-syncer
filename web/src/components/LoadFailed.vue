<script setup lang="ts">
import { useI18n } from "vue-i18n";

const { t } = useI18n();
const reload = () => window.location.reload();
</script>

<template>
  <el-result icon="warning" :title="t('app.loadFailed')">
    <template #extra>
      <el-button type="primary" @click="reload">{{ t("app.reload") }}</el-button>
    </template>
  </el-result>
</template>
