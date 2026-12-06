<script setup lang="ts">
import { ElMessage } from "element-plus";
import { computed, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";

import { api } from "@/api/endpoints";
import type { Credential, CredentialKind, CredentialUpdate, TeamGitServer } from "@/api/types";
import ServerSelect from "@/components/ServerSelect.vue";
import {
  inspectionPassed,
  inspectionProblem,
  inspectionUndescribed,
  useInspection,
} from "@/composables/inspection";
import {
  expiryFromDate,
  MIN_SECRET_BYTES,
  needsInspection,
  secretTooShort,
  suggestedScopes,
} from "@/credentials";
import { utcDate } from "@/format";
import { errorText } from "@/i18n";

// Create a credential, or change one (interaction UX-CRED-01 … 06, design §15.1).
const props = defineProps<{ team: string; servers: TeamGitServer[]; credential: Credential | null }>();
const emit = defineEmits<{ saved: [Credential]; close: [] }>();
const { t } = useI18n();

const editing = props.credential !== null;
const form = reactive({
  name: props.credential?.name ?? "",
  git_server_id: props.credential?.git_server_id ?? "",
  kind: (props.credential?.kind ?? "token") as CredentialKind,
  username: props.credential?.username ?? "",
  secret: "",
  // A date the user gives for credentials that are not inspected (REQ-SRV-06).
  expires: props.credential?.expires_at ? props.credential.expires_at.slice(0, 10) : "",
});
const touched = ref(false);
const saving = ref(false);
const error = ref("");

const inspection = useInspection(props.team);
// What the current result was obtained for: a later change makes it stale.
const inspectedFor = ref("");

const server = computed(() => props.servers.find((s) => s.id === form.git_server_id));
const inspect = computed(() => needsInspection(server.value, form.kind));
const changingSecret = computed(() => !editing || form.secret !== "");
const tooShort = computed(() => changingSecret.value && secretTooShort(form.secret));
// The token inspection reads only the token, so the username is not part of it.
const subject = computed(() => JSON.stringify([form.git_server_id, form.kind, form.secret]));
const result = computed(() => (inspectedFor.value === subject.value ? inspection.result.value : null));
const inspectError = computed(() => (inspectedFor.value === subject.value ? inspection.error.value : ""));
const passed = computed(() => inspectionPassed(result.value));
// GitLab would not describe the token (no API scope): not saved as a GitLab token; the
// message says how to keep it as a plain git credential instead (design §11.1).
const undescribed = computed(() => inspectionUndescribed(result.value));
const problem = computed(() => inspectionProblem(result.value));
const scopes = computed(() => suggestedScopes(server.value?.access));

const canSave = computed(
  () =>
    form.name.trim() !== "" &&
    form.git_server_id !== "" &&
    (form.kind !== "basic" || form.username.trim() !== "") &&
    !tooShort.value &&
    (!inspect.value || !changingSecret.value || passed.value),
);

async function runInspection(): Promise<void> {
  touched.value = true;
  if (!inspect.value || tooShort.value || !changingSecret.value) return;
  const target = subject.value;
  inspectedFor.value = target;
  await inspection.start({
    git_server_id: form.git_server_id,
    kind: form.kind,
    username: form.username,
    secret: form.secret,
  });
}

/** On leaving the field, unless that secret was already inspected (UX-CRED-02). */
function onBlur(): void {
  touched.value = true;
  if (inspectedFor.value !== subject.value) void runInspection();
}

// A new server or kind needs a new inspection; the old result no longer applies.
watch(() => [form.git_server_id, form.kind], () => inspection.reset());

async function save(): Promise<void> {
  touched.value = true;
  if (!canSave.value) return;
  saving.value = true;
  error.value = "";
  const token = result.value?.token ?? null;
  const expires =
    inspect.value && changingSecret.value ? expiryFromDate(token?.expires_at ?? null) : expiryFromDate(form.expires || null);
  try {
    let saved: Credential;
    if (props.credential) {
      const body: CredentialUpdate = { name: form.name.trim(), username: form.username };
      if (form.secret) body.secret = form.secret;
      if (!inspect.value || form.secret) body.expires_at = expires;
      saved = await api.updateCredential(props.team, props.credential.id, body);
    } else {
      saved = await api.createCredential(props.team, {
        name: form.name.trim(),
        git_server_id: form.git_server_id,
        kind: form.kind,
        username: form.username,
        secret: form.secret,
        expires_at: expires,
      });
    }
    ElMessage.success(t("credentials.saved"));
    emit("saved", saved);
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="true"
    :title="editing ? t('credentials.editTitle') : t('credentials.newTitle')"
    width="600px"
    :close-on-click-modal="false"
    @close="emit('close')"
  >
    <el-form label-width="110px" @submit.prevent="save">
      <!-- UX-CRED-01: the server comes first -->
      <el-form-item :label="t('jobEdit.server')" required>
        <ServerSelect v-model="form.git_server_id" :servers="servers" need="read" :disabled="editing" class="wide" />
      </el-form-item>
      <el-form-item :label="t('credentials.kind')">
        <el-radio-group v-model="form.kind" :disabled="editing">
          <el-radio value="token">{{ t("enums.credentialKind.token") }}</el-radio>
          <el-radio value="basic">{{ t("enums.credentialKind.basic") }}</el-radio>
        </el-radio-group>
      </el-form-item>
      <el-form-item :label="t('credentials.name')" required>
        <el-input v-model="form.name" maxlength="100" class="wide" />
      </el-form-item>
      <el-form-item :label="t('credentials.username')" :required="form.kind === 'basic'">
        <el-input v-model="form.username" class="wide" :placeholder="form.kind === 'token' ? t('credentials.usernameOptional') : ''" />
      </el-form-item>
      <el-form-item :label="form.kind === 'token' ? t('credentials.token') : t('credentials.password')" :required="!editing">
        <el-input
          v-model="form.secret"
          type="password"
          show-password
          autocomplete="off"
          class="wide"
          :placeholder="editing ? t('credentials.keepSecret') : ''"
          @blur="onBlur"
        />
        <div v-if="touched && tooShort" class="bad">{{ t("credentials.tooShort", { n: MIN_SECRET_BYTES }) }}</div>
        <div v-if="inspect && scopes.length" class="help">{{ t("credentials.scopeHint", { scopes: scopes.join("、") }) }}</div>
      </el-form-item>

      <el-form-item v-if="inspect && changingSecret" :label="t('credentials.inspection')">
        <div class="inspection">
          <el-button size="small" :loading="inspection.running.value" :disabled="tooShort || !form.git_server_id" @click="runInspection">
            {{ result || inspectError ? t("credentials.reinspect") : t("credentials.inspect") }}
          </el-button>
          <span v-if="inspection.running.value" class="help">{{ t("credentials.inspecting") }}</span>
          <span v-else-if="inspectError" class="bad">{{ inspectError }}</span>
          <span v-else-if="undescribed" class="bad">{{ t("credentials.undescribed") }}</span>
          <span v-else-if="problem" class="bad">{{ problem }}</span>
          <template v-else-if="passed && result?.token">
            <span class="ok">{{ t("credentials.inspectOk", { name: result.token.name }) }}</span>
            <div class="token">
              <!-- UX-CRED-09: without rotation the expiry shows -->
              <div>
                {{ t("credentials.expires") }}:
                {{ result.token.expires_at ?? t("credentials.noExpiry") }}
              </div>
              <div>
                {{ t("credentials.scopes") }}:
                <el-tag v-for="s in result.token.scopes" :key="s" size="small" class="scope">{{ s }}</el-tag>
              </div>
            </div>
          </template>
          <div v-else-if="!result" class="help">{{ t("credentials.mustInspect") }}</div>
        </div>
      </el-form-item>

      <el-form-item v-if="!inspect" :label="t('credentials.expires')">
        <el-date-picker v-model="form.expires" type="date" value-format="YYYY-MM-DD" clearable />
        <div class="help">{{ t("credentials.expiresHint") }}</div>
      </el-form-item>
      <el-form-item v-else-if="editing && !changingSecret && credential?.expires_at" :label="t('credentials.expires')">
        {{ utcDate(credential.expires_at) }}
      </el-form-item>

      <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    </el-form>
    <template #footer>
      <el-button @click="emit('close')">{{ t("app.cancel") }}</el-button>
      <el-button type="primary" :loading="saving" :disabled="!canSave" @click="save">{{ t("app.save") }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.wide {
  width: 100%;
}
.help {
  width: 100%;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.6;
}
.bad {
  width: 100%;
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.6;
}
.ok {
  color: var(--el-color-success);
  margin-left: 8px;
}
.inspection {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.token {
  width: 100%;
  font-size: 12px;
}
.scope {
  margin-right: 4px;
}
</style>
