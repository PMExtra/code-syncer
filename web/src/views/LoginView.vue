<script setup lang="ts">
import { reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";

import { errorText } from "@/i18n";
import { safeRedirect } from "@/navigation";
import { useSession } from "@/stores/session";

const { t } = useI18n();
const session = useSession();
const route = useRoute();
const router = useRouter();

const form = reactive({ username: "", password: "" });
const error = ref("");
const busy = ref(false);


async function submit(): Promise<void> {
  if (!form.username || !form.password) {
    error.value = t("login.required");
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    await session.login(form.username, form.password);
    await router.replace(session.mustChangePassword ? { name: "password" } : safeRedirect(route.query.redirect));
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="center">
    <el-card class="card">
      <template #header>{{ t("app.name") }}</template>
      <el-form label-position="top" @submit.prevent="submit">
        <el-form-item :label="t('login.username')">
          <el-input v-model="form.username" autocomplete="username" name="username" />
        </el-form-item>
        <el-form-item :label="t('login.password')">
          <el-input v-model="form.password" type="password" autocomplete="current-password" name="password" show-password />
        </el-form-item>
        <el-alert v-if="error" :title="error" type="error" :closable="false" class="alert" />
        <el-button type="primary" native-type="submit" :loading="busy" class="submit">{{ t("login.submit") }}</el-button>
      </el-form>
    </el-card>
  </div>
</template>

<style scoped>
.center {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100%;
}
.card {
  width: 360px;
}
.alert {
  margin-bottom: 12px;
}
.submit {
  width: 100%;
}
</style>
