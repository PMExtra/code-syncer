<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";

import { admin, type Team } from "@/api/admin";
import type { Member, Role } from "@/api/types";
import { attempt, confirmed } from "@/composables/confirm";
import { dateTime } from "@/format";
import { errorText } from "@/i18n";
import { ROLES } from "@/roles";
import { useSession } from "@/stores/session";

// Teams and their members (REQ-TEAM-01, REQ-TEAM-02).
const { t } = useI18n();
const session = useSession();

const teams = ref<Team[]>([]);
const loading = ref(true);
const error = ref("");
const form = reactive({ open: false, slug: "", name: "", editing: null as Team | null, busy: false, error: "" });

const shown = ref<Team | null>(null); // the team whose members are open
const members = ref<Member[]>([]);
const membersError = ref("");
const adding = reactive({ username: "", role: "viewer" as Role });

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    teams.value = (await admin.teams()).items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

function openForm(team: Team | null): void {
  Object.assign(form, { open: true, editing: team, slug: team?.slug ?? "", name: team?.name ?? "", error: "" });
}

async function save(): Promise<void> {
  form.busy = true;
  form.error = "";
  try {
    if (form.editing) await admin.renameTeam(form.editing.slug, form.name.trim());
    else await admin.createTeam(form.slug.trim(), form.name.trim());
    form.open = false;
    await load();
  } catch (exc) {
    form.error = errorText(exc);
  } finally {
    form.busy = false;
  }
}

async function remove(team: Team): Promise<void> {
  if (!(await confirmed(t("admin.teams.deleteConfirm", { name: team.name }), t("app.delete")))) return;
  if (await attempt(() => admin.deleteTeam(team.slug), t("admin.deleted"))) {
    await load();
    await session.load(); // the admin may have been a member
  }
}

async function loadMembers(): Promise<void> {
  const slug = shown.value?.slug;
  if (!slug) return;
  membersError.value = "";
  try {
    const items = (await admin.members(slug)).items;
    if (shown.value?.slug === slug) members.value = items; // the drawer may show another team by now
  } catch (exc) {
    if (shown.value?.slug === slug) membersError.value = errorText(exc);
  }
}

async function openMembers(team: Team): Promise<void> {
  shown.value = team;
  members.value = [];
  await loadMembers();
}

/** Membership changes may concern the admin's own teams. */
async function changed(): Promise<void> {
  await loadMembers();
  await session.load();
}

async function addMember(): Promise<void> {
  if (!shown.value || !adding.username.trim()) return;
  const slug = shown.value.slug;
  if (await attempt(() => admin.setMember(slug, adding.username.trim(), adding.role), t("members.saved"))) {
    adding.username = "";
    await changed();
  }
}

async function setRole(member: Member, role: Role): Promise<void> {
  const slug = shown.value?.slug;
  if (slug && (await attempt(() => admin.setMember(slug, member.username, role), t("members.saved")))) await changed();
  else await loadMembers();
}

async function removeMember(member: Member): Promise<void> {
  const slug = shown.value?.slug;
  if (!slug || !(await confirmed(t("members.removeConfirm", { name: member.username }), t("app.remove")))) return;
  if (await attempt(() => admin.removeMember(slug, member.user_id), t("members.removed"))) await changed();
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("admin.nav.admin-teams") }}</h1>
      <div class="spacer" />
      <el-button type="primary" @click="openForm(null)">{{ t("admin.teams.add") }}</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />
    <el-table v-loading="loading" :data="teams" :empty-text="t('app.empty')">
      <el-table-column :label="t('admin.teams.slug')" prop="slug" width="200">
        <template #default="{ row }"><span class="mono">{{ row.slug }}</span></template>
      </el-table-column>
      <el-table-column :label="t('admin.teams.name')" prop="name" min-width="200" />
      <el-table-column :label="t('admin.createdAt')" width="180">
        <template #default="{ row }">{{ dateTime(row.created_at) }}</template>
      </el-table-column>
      <el-table-column :label="t('jobEdit.actions')" width="220" fixed="right">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="openMembers(row as Team)">{{ t("admin.teams.members") }}</el-button>
          <el-button size="small" text type="primary" @click="openForm(row as Team)">{{ t("admin.rename") }}</el-button>
          <el-button size="small" text type="danger" @click="remove(row as Team)">{{ t("app.delete") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="form.open" :title="form.editing ? t('admin.teams.renameTitle') : t('admin.teams.add')" width="460px">
      <el-form label-width="90px" @submit.prevent="save">
        <el-form-item :label="t('admin.teams.slug')" required>
          <el-input v-model="form.slug" :disabled="form.editing !== null" maxlength="64" :placeholder="t('admin.teams.slugHint')" />
        </el-form-item>
        <el-form-item :label="t('admin.teams.name')" required>
          <el-input v-model="form.name" maxlength="200" />
        </el-form-item>
        <el-alert v-if="form.error" :title="form.error" type="error" :closable="false" />
      </el-form>
      <template #footer>
        <el-button @click="form.open = false">{{ t("app.cancel") }}</el-button>
        <el-button type="primary" :loading="form.busy" :disabled="!form.slug.trim() || !form.name.trim()" @click="save">
          {{ t("app.save") }}
        </el-button>
      </template>
    </el-dialog>

    <el-drawer :model-value="shown !== null" :title="t('admin.teams.membersOf', { name: shown?.name ?? '' })" size="520px" @close="shown = null">
      <el-alert v-if="membersError" :title="membersError" type="error" :closable="false" />
      <el-table :data="members" size="small" :empty-text="t('app.empty')">
        <el-table-column :label="t('members.username')" prop="username" />
        <el-table-column :label="t('members.role')" width="150">
          <template #default="{ row }">
            <el-select :model-value="row.role" size="small" @update:model-value="(role: Role) => setRole(row as Member, role)">
              <el-option v-for="r in ROLES" :key="r" :label="t(`enums.role.${r}`)" :value="r" />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column width="80">
          <template #default="{ row }">
            <el-button size="small" text type="danger" @click="removeMember(row as Member)">{{ t("app.remove") }}</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-form inline size="small" class="add" @submit.prevent="addMember">
        <el-form-item>
          <el-input v-model="adding.username" :placeholder="t('members.usernameHint')" />
        </el-form-item>
        <el-form-item>
          <el-select v-model="adding.role" class="role">
            <el-option v-for="r in ROLES" :key="r" :label="t(`enums.role.${r}`)" :value="r" />
          </el-select>
        </el-form-item>
        <el-form-item>
          <el-button type="primary" :disabled="!adding.username.trim()" @click="addMember">{{ t("members.add") }}</el-button>
        </el-form-item>
      </el-form>
    </el-drawer>
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
.add {
  margin-top: 16px;
}
.role {
  width: 110px;
}
</style>
