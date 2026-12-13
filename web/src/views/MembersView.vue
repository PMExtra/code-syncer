<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus";
import { onMounted, reactive, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";

import { api } from "@/api/endpoints";
import type { Member, Role } from "@/api/types";
import { errorText } from "@/i18n";
import { ROLES } from "@/roles";
import { useSession } from "@/stores/session";

// Team members; owners add existing users and change roles (REQ-TEAM-01, design §5.1).
const { t } = useI18n();
const route = useRoute();
const router = useRouter();
const session = useSession();
const team = String(route.params.team);

const members = ref<Member[]>([]);
const loading = ref(true);
const error = ref("");
const adding = reactive({ open: false, username: "", role: "viewer" as Role, busy: false, error: "" });

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    members.value = (await api.members(team)).items;
  } catch (exc) {
    error.value = errorText(exc);
  } finally {
    loading.value = false;
  }
}

/** A change to the user's own role shows in what they may do here. */
async function afterChange(userId: string): Promise<void> {
  if (userId !== session.me?.user.id) return load();
  await session.load();
  // Someone who left the team can no longer see it.
  if (!session.teams.some((m) => m.slug === team)) await router.push({ name: "home" });
  else await load();
}

async function setRole(member: Member, role: Role): Promise<void> {
  try {
    await api.setMember(team, member.username, role);
    ElMessage.success(t("members.saved"));
  } catch (exc) {
    ElMessage.error(errorText(exc));
  }
  await afterChange(member.user_id);
}

async function add(): Promise<void> {
  if (!adding.username.trim()) return;
  adding.busy = true;
  adding.error = "";
  try {
    const out = await api.setMember(team, adding.username.trim(), adding.role);
    adding.open = false;
    adding.username = "";
    ElMessage.success(t("members.saved"));
    await afterChange(out.user_id);
  } catch (exc) {
    adding.error = errorText(exc);
  } finally {
    adding.busy = false;
  }
}

async function remove(member: Member): Promise<void> {
  try {
    await ElMessageBox.confirm(t("members.removeConfirm", { name: member.username }), t("app.confirm"), {
      type: "warning",
      confirmButtonText: t("app.remove"),
    });
  } catch {
    return;
  }
  try {
    await api.removeMember(team, member.user_id);
    ElMessage.success(t("members.removed"));
  } catch (exc) {
    ElMessage.error(errorText(exc));
  }
  await afterChange(member.user_id);
}

onMounted(load);
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h1>{{ t("members.title") }}</h1>
      <div class="spacer" />
      <el-button v-if="session.can('owner')" type="primary" @click="adding.open = true">{{ t("members.add") }}</el-button>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon>
      <el-button size="small" @click="load">{{ t("app.retry") }}</el-button>
    </el-alert>
    <el-table v-loading="loading" :data="members" :empty-text="t('app.empty')">
      <el-table-column :label="t('members.username')" prop="username" min-width="200" />
      <el-table-column :label="t('members.role')" width="200">
        <template #default="{ row }">
          <el-select
            v-if="session.can('owner')"
            :model-value="row.role"
            size="small"
            @update:model-value="(role: Role) => setRole(row as Member, role)"
          >
            <el-option v-for="r in ROLES" :key="r" :label="t(`enums.role.${r}`)" :value="r" />
          </el-select>
          <span v-else>{{ t(`enums.role.${row.role}`) }}</span>
        </template>
      </el-table-column>
      <el-table-column v-if="session.can('owner')" :label="t('jobEdit.actions')" width="120">
        <template #default="{ row }">
          <el-button size="small" text type="danger" @click="remove(row as Member)">{{ t("app.remove") }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="adding.open" :title="t('members.add')" width="420px">
      <el-form label-width="80px" @submit.prevent="add">
        <el-form-item :label="t('members.username')" required>
          <el-input v-model="adding.username" :placeholder="t('members.usernameHint')" />
        </el-form-item>
        <el-form-item :label="t('members.role')">
          <el-select v-model="adding.role">
            <el-option v-for="r in ROLES" :key="r" :label="t(`enums.role.${r}`)" :value="r" />
          </el-select>
        </el-form-item>
        <el-alert v-if="adding.error" :title="adding.error" type="error" :closable="false" />
      </el-form>
      <template #footer>
        <el-button @click="adding.open = false">{{ t("app.cancel") }}</el-button>
        <el-button type="primary" :loading="adding.busy" :disabled="!adding.username.trim()" @click="add">
          {{ t("members.add") }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.spacer {
  flex: 1;
}
</style>
