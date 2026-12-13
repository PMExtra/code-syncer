<script setup lang="ts">
import { computed } from "vue";
import { RouterView } from "vue-router";

import { elementLocales, i18n } from "@/i18n";

// Element Plus is not installed globally, so its texts follow the locale here.
const locale = computed(() => elementLocales[i18n.global.locale.value]);
</script>

<template>
  <el-config-provider :locale="locale">
    <RouterView />
  </el-config-provider>
</template>
