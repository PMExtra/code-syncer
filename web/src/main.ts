// Element Plus components and their styles are imported where they are used
// (vite.config.ts), so each feature's bundle carries only what it needs
// (REQ-UI-01, design §15.1). Components called as functions need their styles here.
import "element-plus/es/components/message/style/css";
import "element-plus/es/components/message-box/style/css";
import "./style.css";

import { createPinia } from "pinia";
import { createApp } from "vue";

import { setUnauthenticatedHandler } from "@/api/client";
import App from "@/App.vue";
import { i18n } from "@/i18n";
import { reloadOnChunkError } from "@/lazy";
import { router } from "@/router";
import { useSession } from "@/stores/session";

const app = createApp(App);
const pinia = createPinia();
app.use(pinia);
app.use(i18n);
app.use(router);
reloadOnChunkError(router);

setUnauthenticatedHandler(() => {
  useSession(pinia).clear();
  const here = router.currentRoute.value;
  if (here.name !== "login") void router.push({ name: "login", query: { redirect: here.fullPath } });
});

app.mount("#app");
