<script setup lang="ts">
import { useI18n } from "vue-i18n";
import { RouterLink, useRoute } from "vue-router";

const { t } = useI18n();
const route = useRoute();
</script>

<template>
  <div class="page">
    <el-result icon="warning" :title="t('forbidden.title')">
      <template #extra>
        <RouterLink :to="{ name: 'overview', params: { team: route.params.team } }">{{ t("forbidden.back") }}</RouterLink>
      </template>
    </el-result>
  </div>
</template>
