<script setup lang="ts">
import { useI18n } from "vue-i18n";
import { RouterLink } from "vue-router";

const { t } = useI18n();
</script>

<template>
  <div class="page">
    <el-result icon="warning" :title="t('notFound.title')">
      <template #extra>
        <RouterLink to="/">{{ t("notFound.back") }}</RouterLink>
      </template>
    </el-result>
  </div>
</template>
