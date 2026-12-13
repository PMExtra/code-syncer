<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";

import { admin, type GitServer, type GitServerInput, type Team, type TeamAccess, type Zone } from "@/api/admin";
import type { Access } from "@/api/types";
import { attempt, confirmed } from "@/composables/confirm";
import { errorText } from "@/i18n";

// Git servers, their zone, and each team's access level (REQ-SRV-01, REQ-SRV-04).
const { t } = useI18n();
const ACCESS: Access[] = ["hidden", "visible", "read", "write"];

const servers = ref<GitServer[]>([]);
const zones = ref<Zone[]>([]);
const teams = ref<Team[]>([]);
const loading = ref(true);
const error = ref("");
const form = reactive({
  open: false,
  editing: null as GitServer | null,
  name: "",
  provider: "gitlab" as GitServerInput["provider"],
  http_url: "",
  ssh_url: "",
  ssh_known_hosts: "", // empty when editing: keep the current ones
  zone_id: "",
  default_access: "hidden" as Access,
  ca_bundle: "", // empty when editing: keep the current one
  clear_ca: false, // editing: remove the current one
  busy: false,
  error: "",
});

const shown = ref<GitServer | null>(null);
const overrides = ref<TeamAccess[]>([]);
const accessError = ref("");
const adding = reactive({ team: "", access: "read" as Access });

const zoneNames = computed(() => Object.fromEntries(zones.value.map((z) => [z.id, z.name])));
const freeTeams = computed(() => teams.value.filter((tm) => !overrides.value.some((o) => o.team_id === tm.id)));

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const [s, z, tm] = await Promise.all([admin.gitServers(), admin.zones(), admin.teams()]);
    servers.value = s.items;
    zones.value = z.items;
    teams.value = tm.items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

function openForm(server: GitServer | null): void {
  Object.assign(form, {
    open: true,
    editing: server,
    name: server?.name ?? "",
    provider: server?.provider ?? "gitlab",
    http_url: server?.http_url ?? "",
    ssh_url: server?.ssh_url ?? "",
    ssh_known_hosts: "",
    zone_id: server?.zone_id ?? zones.value[0]?.id ?? "",
    default_access: server?.default_access ?? "hidden",
    ca_bundle: "",
    clear_ca: false,
    error: "",
  });
}

async function save(): Promise<void> {
  form.busy = true;
  form.error = "";
  const body: Partial<GitServerInput> = {
    name: form.name.trim(),
    provider: form.provider,
    http_url: form.http_url.trim() || null,
    ssh_url: form.ssh_url.trim() || null,
    zone_id: form.zone_id,
    default_access: form.default_access,
  };
  // Host keys go with the SSH address; blank keeps the saved ones (design §8.9).
  if (form.ssh_known_hosts.trim()) body.ssh_known_hosts = form.ssh_known_hosts.trim();
  if (form.ca_bundle.trim()) body.ca_bundle = form.ca_bundle.trim();
  else if (form.editing && form.clear_ca) body.ca_bundle = null;
  try {
    if (form.editing) await admin.updateGitServer(form.editing.id, body);
    else await admin.createGitServer(body as GitServerInput);
    form.open = false;
    await load();
  } catch (exc) {
    form.error = errorText(exc);
  } finally {
    form.busy = false;
  }
}

async function remove(server: GitServer): Promise<void> {
  if (!(await confirmed(t("admin.servers.deleteConfirm", { name: server.name }), t("app.delete")))) return;
  if (await attempt(() => admin.deleteGitServer(server.id), t("admin.deleted"))) await load();
}

async function loadAccess(): Promise<void> {
  const id = shown.value?.id;
  if (!id) return;
  accessError.value = "";
  try {
    const items = (await admin.teamAccess(id)).items;
    if (shown.value?.id === id) overrides.value = items; // the drawer may show another server by now
  } catch (exc) {
    if (shown.value?.id === id) accessError.value = errorText(exc);
  }
}

async function openAccess(server: GitServer): Promise<void> {
  shown.value = server;
  overrides.value = [];
  adding.team = "";
  await loadAccess();
}

async function setAccess(team: string, access: Access): Promise<void> {
  const id = shown.value?.id;
  if (id && (await attempt(() => admin.setTeamAccess(id, team, access), t("admin.saved")))) adding.team = "";
  await loadAccess();
}

async function removeAccess(row: TeamAccess): Promise<void> {
  const id = shown.value?.id;
  if (id && (await attempt(() => admin.removeTeamAccess(id, row.team_id), t("admin.saved")))) await loadAccess();
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-servers") }}</h1>
      <div class="spacer" />
      <el-button type="primary" :disabled="zones.length === 0" @click="openForm(null)">{{ t("admin.servers.add") }}</el-button>
    </div>
    <el-alert v-if="!loading && zones.length === 0" :title="t('admin.servers.needZone')" type="info" :closable="false" class="block" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-table v-loading="loading" :data="servers" :empty-text="t('app.empty')">
      <el-table-column :label="t('admin.servers.name')" prop="name" width="160" />
      <el-table-column :label="t('admin.servers.provider')" width="100">
        <template #default="{ row }">{{ t(`enums.provider.${row.provider}`) }}</template>
      </el-table-column>
      <el-table-column :label="t('admin.servers.url')" min-width="240">
        <template #default="{ row }">
          <div v-if="row.http_url" class="mono">{{ row.http_url }}</div>
          <div v-if="row.ssh_url" class="mono">
            {{ row.ssh_url }}
            <el-tooltip placement="top">
              <template #content>
                <div v-for="k in row.ssh_host_keys" :key="k">{{ k }}</div>
              </template>
              <el-tag size="small" type="info" class="keys">{{ t("admin.servers.hostKeyCount", { n: row.ssh_host_keys.length }) }}</el-tag>
            </el-tooltip>
          </div>
        </template>
      </el-table-column>
      <el-table-column :label="t('admin.servers.zone')" width="140">
        <template #default="{ row }">{{ zoneNames[row.zone_id] ?? row.zone_id }}</template>
      </el-table-column>
      <el-table-column :label="t('admin.servers.defaultAccess')" width="110">
        <template #default="{ row }">{{ t(`enums.access.${row.default_access}`) }}</template>
      </el-table-column>
      <el-table-column :label="t('jobEdit.actions')" width="230" fixed="right">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="openAccess(row as GitServer)">{{ t("admin.servers.teamAccess") }}</el-button>
          <el-button size="small" text type="primary" @click="openForm(row as GitServer)">{{ t("app.edit") }}</el-button>
          <el-button size="small" text type="danger" @click="remove(row as GitServer)">{{ t("app.delete") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="form.open" :title="form.editing ? t('admin.servers.editTitle') : t('admin.servers.add')" width="600px">
      <el-form label-width="110px" @submit.prevent="save">
        <el-form-item :label="t('admin.servers.name')" required>
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item :label="t('admin.servers.provider')">
          <el-radio-group v-model="form.provider">
            <el-radio value="gitlab">{{ t("enums.provider.gitlab") }}</el-radio>
            <el-radio value="generic">{{ t("enums.provider.generic") }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item :label="t('admin.servers.url')">
          <el-input v-model="form.http_url" placeholder="https://gitlab.example.com" />
        </el-form-item>
        <el-form-item :label="t('admin.servers.sshUrl')">
          <el-input v-model="form.ssh_url" placeholder="ssh://git@gitlab.example.com:22" />
          <div class="help">{{ t("admin.servers.urlsHint") }}</div>
        </el-form-item>
        <el-form-item v-if="form.ssh_url.trim()" :label="t('admin.servers.hostKeys')" :required="!form.editing?.ssh_url">
          <el-input
            v-model="form.ssh_known_hosts"
            type="textarea"
            :rows="3"
            class="mono"
            :placeholder="form.editing?.ssh_url ? t('admin.servers.hostKeysKeep') : t('admin.servers.hostKeysHint')"
          />
          <div v-for="k in form.editing?.ssh_url ? form.editing.ssh_host_keys : []" :key="k" class="help mono">{{ k }}</div>
          <div class="help">{{ t("admin.servers.hostKeysHelp") }}</div>
        </el-form-item>
        <el-form-item :label="t('admin.servers.zone')" required>
          <el-select v-model="form.zone_id">
            <el-option v-for="z in zones" :key="z.id" :label="z.name" :value="z.id" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('admin.servers.defaultAccess')">
          <el-select v-model="form.default_access">
            <el-option v-for="a in ACCESS" :key="a" :label="t(`enums.access.${a}`)" :value="a" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('admin.servers.ca')">
          <el-input
            v-model="form.ca_bundle"
            type="textarea"
            :rows="4"
            class="mono"
            :placeholder="form.editing ? t('admin.servers.caKeep') : t('admin.servers.caHint')"
          />
          <el-checkbox v-if="form.editing" v-model="form.clear_ca" :disabled="form.ca_bundle.trim() !== ''">
            {{ t("admin.servers.caClear") }}
          </el-checkbox>
        </el-form-item>
        <el-alert v-if="form.error" :title="form.error" type="error" :closable="false" />
      </el-form>
      <template #footer>
        <el-button @click="form.open = false">{{ t("app.cancel") }}</el-button>
        <el-button
          type="primary"
          :loading="form.busy"
          :disabled="!form.name.trim() || (!form.http_url.trim() && !form.ssh_url.trim()) || !form.zone_id"
          @click="save"
        >
          {{ t("app.save") }}
        </el-button>
      </template>
    </el-dialog>

    <el-drawer :model-value="shown !== null" :title="t('admin.servers.accessOf', { name: shown?.name ?? '' })" size="520px" @close="shown = null">
      <p class="help">
        {{ t("admin.servers.accessHint", { access: shown ? t(`enums.access.${shown.default_access}`) : "" }) }}
      </p>
      <el-alert v-if="accessError" :title="accessError" type="error" :closable="false" />
      <el-table :data="overrides" size="small" :empty-text="t('admin.servers.noOverride')">
        <el-table-column :label="t('audit.team')" prop="team" />
        <el-table-column :label="t('admin.servers.access')" width="140">
          <template #default="{ row }">
            <el-select :model-value="row.access" size="small" @update:model-value="(a: Access) => setAccess(row.team, a)">
              <el-option v-for="a in ACCESS" :key="a" :label="t(`enums.access.${a}`)" :value="a" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column width="110">
          <template #default="{ row }">
            <el-button size="small" text type="danger" @click="removeAccess(row as TeamAccess)">{{ t("admin.servers.useDefault") }}</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-form inline size="small" class="add">
        <el-form-item>
          <el-select v-model="adding.team" :placeholder="t('admin.servers.chooseTeam')" class="team">
            <el-option v-for="tm in freeTeams" :key="tm.id" :label="tm.name" :value="tm.slug" />
          </el-select>
        </el-form-item>
        <el-form-item>
          <el-select v-model="adding.access" class="access">
            <el-option v-for="a in ACCESS" :key="a" :label="t(`enums.access.${a}`)" :value="a" />
          </el-select>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :disabled="!adding.team" @click="setAccess(adding.team, adding.access)">
            {{ t("admin.servers.override") }}
          </el-button>
        </el-form-item>
      </el-form>
    </el-drawer>
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.block {
  margin-bottom: 12px;
}
.help {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.keys {
  margin-left: 6px;
}
.add {
  margin-top: 16px;
}
.team {
  width: 180px;
}
.access {
  width: 100px;
}
</style>
