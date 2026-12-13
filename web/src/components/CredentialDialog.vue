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
  API_SCOPE,
  apiCapable,
  DEFAULT_REMINDER_DAYS,
  expiryFromDate,
  kindAvailable,
  MIN_SECRET_BYTES,
  secretTooShort,
  suggestedScopes,
} from "@/credentials";
import { utcDate } from "@/format";
import { errorText } from "@/i18n";

// Create a credential, or change one (design §15.1, ADR-0020).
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
  // API integration: off unless chosen (ADR-0020).
  api: props.credential?.api_enabled ?? false,
  // Without API integration the user gives the expiry, for a reminder (UX-CRED-11).
  remind: props.credential?.expiry_reminder_enabled ?? false,
  expires: props.credential?.expires_at ? props.credential.expires_at.slice(0, 10) : "",
  days: props.credential?.reminder_days ?? DEFAULT_REMINDER_DAYS,
});
const touched = ref(false);
const saving = ref(false);
const error = ref("");

const inspection = useInspection(props.team);
// What the current result was obtained for: a later change makes it stale.
const inspectedFor = ref("");

const server = computed(() => props.servers.find((s) => s.id === form.git_server_id));
const canApi = computed(() => apiCapable(server.value, form.kind));
// Where the switch cannot show (e.g. the server is no longer listed), the saved state holds.
const useApi = computed(() => (canApi.value ? form.api : (props.credential?.api_enabled ?? false)));
const changingSecret = computed(() => !editing || form.secret !== "");
// Turning API integration on, or a new token while on, needs an inspection (design §11.1).
const inspect = computed(() => canApi.value && useApi.value && (changingSecret.value || !props.credential?.api_enabled));
const tooShort = computed(() => changingSecret.value && secretTooShort(form.secret));
// The token inspection reads only the token, so the username is not part of it.
const subject = computed(() => JSON.stringify([form.git_server_id, form.kind, form.secret]));
const result = computed(() => (inspectedFor.value === subject.value ? inspection.result.value : null));
const inspectError = computed(() => (inspectedFor.value === subject.value ? inspection.error.value : ""));
const passed = computed(() => inspectionPassed(result.value));
const lacksScope = computed(() => passed.value && !(result.value?.token?.scopes ?? []).includes(API_SCOPE));
// The platform would not describe the token: it has no API scope (design §11.1).
const undescribed = computed(() => inspectionUndescribed(result.value));
const problem = computed(() => inspectionProblem(result.value));
const isSsh = computed(() => form.kind === "ssh_key");
const scopes = computed(() => (isSsh.value ? [] : suggestedScopes(server.value?.access, useApi.value)));
const KINDS: CredentialKind[] = ["token", "basic", "ssh_key"];

const canSave = computed(
  () =>
    form.name.trim() !== "" &&
    form.git_server_id !== "" &&
    kindAvailable(server.value, form.kind) &&
    (form.kind !== "basic" || form.username.trim() !== "") &&
    !tooShort.value &&
    (useApi.value || !form.remind || form.expires !== "") &&
    (!inspect.value || (passed.value && !lacksScope.value)),
);

async function runInspection(): Promise<void> {
  touched.value = true;
  if (!inspect.value || tooShort.value) return;
  inspectedFor.value = subject.value;
  if (changingSecret.value) {
    await inspection.start({
      git_server_id: form.git_server_id,
      kind: form.kind,
      username: form.username,
      secret: form.secret,
      api: true,
    });
  } else if (props.credential) {
    // Turning it on for the saved token: inspect that one.
    await inspection.start({ credential_id: props.credential.id, api: true });
  }
}

/** On leaving the field, unless that secret was already inspected (UX-CRED-02). */
function onBlur(): void {
  touched.value = true;
  if (inspect.value && changingSecret.value && inspectedFor.value !== subject.value) void runInspection();
}

// A new server or kind needs a new inspection; the old result no longer applies.
watch(
  () => [form.git_server_id, form.kind],
  () => {
    inspection.reset();
    if (!canApi.value) form.api = false;
  },
);
// A server without the kind's address: pick one it has (ADR-0022).
watch(
  () => form.git_server_id,
  () => {
    if (!editing && !kindAvailable(server.value, form.kind)) {
      form.kind = KINDS.find((k) => kindAvailable(server.value, k)) ?? form.kind;
    }
  },
);

async function copyPublicKey(): Promise<void> {
  if (!props.credential?.ssh_public_key) return;
  try {
    await navigator.clipboard.writeText(props.credential.ssh_public_key);
    ElMessage.success(t("credentials.copied"));
  } catch {
    ElMessage.error(t("credentials.copyFailed"));
  }
}

async function save(): Promise<void> {
  touched.value = true;
  if (!canSave.value) return;
  saving.value = true;
  error.value = "";
  // With API integration the expiry comes from the platform (design §11.1); without,
  // it is kept only for a reminder (design §11.2).
  const remind = useApi.value ? undefined : form.remind;
  const expires = useApi.value ? undefined : form.remind ? expiryFromDate(form.expires) : null;
  const proof = inspect.value ? result.value?.id : undefined;
  try {
    let saved: Credential;
    if (props.credential) {
      const body: CredentialUpdate = { name: form.name.trim(), username: form.username };
      if (form.secret) body.secret = form.secret;
      // Sent only as the user's choice, from a switch they could see.
      if (canApi.value && form.api !== props.credential.api_enabled) body.api_enabled = form.api;
      if (proof) body.inspection_id = proof;
      if (remind !== undefined) body.expiry_reminder_enabled = remind;
      if (remind) body.expires_at = expires;
      if (form.days !== props.credential.reminder_days) body.reminder_days = form.days;
      saved = await api.updateCredential(props.team, props.credential.id, body);
    } else {
      saved = await api.createCredential(props.team, {
        name: form.name.trim(),
        git_server_id: form.git_server_id,
        kind: form.kind,
        username: form.username,
        secret: form.secret,
        expires_at: expires ?? null,
        // With API integration the reminder follows the switch: not the user's to send.
        ...(remind !== undefined ? { expiry_reminder_enabled: remind } : {}),
        reminder_days: form.days,
        api_enabled: useApi.value,
        ...(proof ? { inspection_id: proof } : {}),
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
          <el-radio v-for="k in KINDS" :key="k" :value="k" :disabled="!kindAvailable(server, k)">
            {{ t(`enums.credentialKind.${k}`) }}
          </el-radio>
        </el-radio-group>
        <div v-if="server && !kindAvailable(server, 'ssh_key')" class="help">{{ t("credentials.noSshUrl") }}</div>
      </el-form-item>
      <el-form-item v-if="canApi" :label="t('credentials.api')">
        <el-switch v-model="form.api" />
        <div class="help">{{ t("credentials.apiHint") }}</div>
      </el-form-item>
      <el-form-item :label="t('credentials.name')" required>
        <el-input v-model="form.name" maxlength="100" class="wide" />
      </el-form-item>
      <el-form-item :label="isSsh ? t('credentials.sshUser') : t('credentials.username')" :required="form.kind === 'basic'">
        <el-input
          v-model="form.username"
          class="wide"
          :placeholder="isSsh ? t('credentials.sshUserHint') : form.kind === 'token' ? t('credentials.usernameOptional') : ''"
        />
      </el-form-item>
      <el-form-item v-if="isSsh" :label="t('credentials.privateKey')" :required="!editing">
        <el-input
          v-model="form.secret"
          type="textarea"
          :rows="6"
          autocomplete="off"
          spellcheck="false"
          class="wide key"
          :placeholder="editing ? t('credentials.keepSecret') : t('credentials.privateKeyHint')"
        />
        <div v-if="touched && tooShort" class="bad">{{ t("credentials.tooShort", { n: MIN_SECRET_BYTES }) }}</div>
        <div class="help">{{ t("credentials.noPassphrase") }}</div>
      </el-form-item>
      <el-form-item v-if="isSsh && credential?.ssh_public_key" :label="t('credentials.publicKey')">
        <div class="public">
          <code class="mono">{{ credential.ssh_public_key }}</code>
          <div class="help">
            {{ credential.ssh_fingerprint }}
            <el-button size="small" text type="primary" @click="copyPublicKey">{{ t("credentials.copy") }}</el-button>
          </div>
          <div class="help">{{ t("credentials.publicKeyHint") }}</div>
        </div>
      </el-form-item>
      <el-form-item v-if="!isSsh" :label="form.kind === 'token' ? t('credentials.token') : t('credentials.password')" :required="!editing">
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
        <div v-if="scopes.length" class="help">{{ t("credentials.scopeHint", { scopes: scopes.join("、") }) }}</div>
      </el-form-item>

      <el-form-item v-if="inspect" :label="t('credentials.inspection')">
        <div class="inspection">
          <el-button size="small" :loading="inspection.running.value" :disabled="tooShort || !form.git_server_id" @click="runInspection">
            {{ result || inspectError ? t("credentials.reinspect") : t("credentials.inspect") }}
          </el-button>
          <span v-if="inspection.running.value" class="help">{{ t("credentials.inspecting") }}</span>
          <span v-else-if="inspectError" class="bad">{{ inspectError }}</span>
          <span v-else-if="undescribed" class="bad">{{ t("credentials.undescribed") }}</span>
          <span v-else-if="problem" class="bad">{{ problem }}</span>
          <span v-else-if="lacksScope" class="bad">{{ t("credentials.needsApiScope") }}</span>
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

      <!-- UX-CRED-11: without an inspection, a reminder of a date the user gives -->
      <el-form-item v-if="!useApi" :label="t('credentials.reminder')">
        <el-switch v-model="form.remind" />
        <div class="help">{{ t("credentials.reminderHint") }}</div>
      </el-form-item>
      <el-form-item v-if="!useApi && form.remind" :label="t('credentials.expires')" required>
        <el-date-picker v-model="form.expires" type="date" value-format="YYYY-MM-DD" />
        <div v-if="touched && !form.expires" class="bad">{{ t("credentials.needExpiry") }}</div>
      </el-form-item>
      <el-form-item v-else-if="useApi && !inspect && credential?.expires_at" :label="t('credentials.expires')">
        {{ utcDate(credential.expires_at) }}
      </el-form-item>
      <el-form-item v-if="useApi || form.remind" :label="t('credentials.reminderDays')">
        <el-input-number v-model="form.days" :min="1" :max="90" :step="1" step-strictly />
        <span class="unit">{{ t("credentials.reminderDaysUnit") }}</span>
        <div class="help">{{ useApi ? t("credentials.reminderApiHint") : t("credentials.reminderDaysHint") }}</div>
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
.unit {
  margin-left: 8px;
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
.key :deep(textarea) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
}
.public {
  width: 100%;
}
.public code {
  display: block;
  word-break: break-all;
  line-height: 1.5;
}
</style>
