<script setup lang="ts">
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";

import NotifyChannelPanel from "@/components/NotifyChannelPanel.vue";
import { useSession } from "@/stores/session";

// Team notification channels: visible to every member, changed by maintainers (REQ-NTF-01).
const { t } = useI18n();
const route = useRoute();
const session = useSession();
const team = String(route.params.team);
</script>

<template>
  <div class="page">
    <NotifyChannelPanel :team="team" :can-edit="session.can('maintainer')">
      <template #title>
        <h1>{{ t("notify.title") }}</h1>
      </template>
    </NotifyChannelPanel>
  </div>
</template>
