import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import { nextTick } from "vue";

import type { Credential, TeamGitServer } from "@/api/types";
import CredentialDialog from "@/components/CredentialDialog.vue";
import { i18n } from "@/i18n";
import zhCN from "@/locales/zh-CN.json";

const server = (provider: "gitlab" | "generic"): TeamGitServer => ({
  id: provider,
  name: provider,
  provider,
  http_url: "https://git.example",
  ssh_url: null,
  zone_id: "z",
  access: "write",
  api_capable: provider === "gitlab",
});

const credential = (over: Partial<Credential> = {}): Credential => ({
  id: "c",
  name: "c",
  git_server_id: "generic",
  kind: "token",
  username: "",
  api_enabled: false,
  status: "unknown",
  last_checked_at: null,
  last_error: null,
  expires_at: null,
  expiry_reminder_enabled: false,
  reminder_days: 15,
  created_at: "2026-12-01T00:00:00Z",
  usable: true,
  ssh_public_key: null,
  ssh_fingerprint: null,
  ...over,
});

async function open(saved: Credential) {
  const wrapper = mount(CredentialDialog, {
    props: { team: "t", servers: [server("gitlab"), server("generic")], credential: saved },
    // The dialog renders in place instead of teleporting to <body>; the server picker
    // (an Element Plus select, which does not run in jsdom) is not under test.
    global: { plugins: [i18n], stubs: { teleport: true, ServerSelect: true } },
  });
  await flushPromises(); // the dialog renders its body once open
  return wrapper;
}

const labels = (wrapper: Awaited<ReturnType<typeof open>>) =>
  wrapper.findAll(".el-form-item__label").map((label) => label.text());

const text = zhCN.credentials;

describe("credential dialog", () => {
  it("offers an expiry reminder without API integration, dates only once on (REQ-SRV-06)", async () => {
    const wrapper = await open(credential());
    expect(labels(wrapper)).toContain(text.reminder);
    expect(wrapper.text()).toContain(text.reminderHint);
    expect(labels(wrapper)).not.toContain(text.expires);
    expect(labels(wrapper)).not.toContain(text.reminderDays);

    const reminder = wrapper.findAll(".el-form-item").find((item) => item.find(".el-form-item__label").text() === text.reminder);
    await reminder!.find(".el-switch").trigger("click");
    await nextTick();
    expect(labels(wrapper)).toContain(text.expires);
    expect(labels(wrapper)).toContain(text.reminderDays);
  });

  it("shows a saved reminder with its date and threshold (REQ-SRV-06)", async () => {
    const wrapper = await open(credential({ expiry_reminder_enabled: true, expires_at: "2027-01-31T00:00:00Z" }));
    expect(labels(wrapper)).toContain(text.expires);
    expect(labels(wrapper)).toContain(text.reminderDays);
  });

  it("with API integration, the reminder follows the token instead (ADR-0020)", async () => {
    const wrapper = await open(credential({ git_server_id: "gitlab", api_enabled: true, expires_at: "2027-01-31T00:00:00Z" }));
    expect(labels(wrapper)).not.toContain(text.reminder);
    expect(labels(wrapper)).toContain(text.reminderDays);
    expect(wrapper.text()).toContain(text.reminderApiHint);
  });
});
