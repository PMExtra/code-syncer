<script setup lang="ts">
import { ElMessage } from "element-plus";
import { reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { RouterLink, useRouter } from "vue-router";

import { errorText } from "@/i18n";
import { useSession } from "@/stores/session";

const MIN_LENGTH = 10; // the Server's rule (PasswordChangeIn)

const { t } = useI18n();
const session = useSession();
const router = useRouter();
const forced = session.mustChangePassword;

const form = reactive({ old: "", next: "", confirm: "" });
const error = ref("");
const busy = ref(false);

async function submit(): Promise<void> {
  if (form.next.length < MIN_LENGTH) error.value = t("password.tooShort", { min: MIN_LENGTH });
  else if (form.next !== form.confirm) error.value = t("password.mismatch");
  else if (form.next === form.old) error.value = t("password.sameAsOld");
  else error.value = "";
  if (error.value) return;
  busy.value = true;
  try {
    await session.changePassword(form.old, form.next);
    ElMessage.success(t("password.done"));
    await router.replace({ name: "home" });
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
      <template #header>{{ t("password.title") }}</template>
      <el-alert v-if="forced" :title="t('password.forced')" type="warning" :closable="false" class="alert" />
      <el-form label-position="top" @submit.prevent="submit">
        <el-form-item :label="t('password.old')">
          <el-input v-model="form.old" type="password" autocomplete="current-password" show-password />
        </el-form-item>
        <el-form-item :label="t('password.new')">
          <el-input v-model="form.next" type="password" autocomplete="new-password" show-password />
        </el-form-item>
        <el-form-item :label="t('password.confirm')">
          <el-input v-model="form.confirm" type="password" autocomplete="new-password" show-password />
        </el-form-item>
        <el-alert v-if="error" :title="error" type="error" :closable="false" class="alert" />
        <el-button type="primary" native-type="submit" :loading="busy" class="submit">{{ t("password.submit") }}</el-button>
        <RouterLink v-if="!forced" :to="{ name: 'home' }" class="cancel">{{ t("password.cancel") }}</RouterLink>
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
  width: 380px;
}
.alert {
  margin-bottom: 12px;
}
.submit {
  width: 100%;
}
.cancel {
  display: block;
  margin-top: 12px;
  text-align: center;
}
</style>
