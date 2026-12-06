import "element-plus/dist/index.css";
import "./style.css";

import ElementPlus from "element-plus";
import { createPinia } from "pinia";
import { createApp } from "vue";

import { setUnauthenticatedHandler } from "@/api/client";
import App from "@/App.vue";
import { elementLocales, i18n } from "@/i18n";
import { router } from "@/router";
import { useSession } from "@/stores/session";

const app = createApp(App);
const pinia = createPinia();
app.use(pinia);
app.use(i18n);
app.use(ElementPlus, { locale: elementLocales[i18n.global.locale.value] });
app.use(router);

setUnauthenticatedHandler(() => {
  useSession(pinia).clear();
  const here = router.currentRoute.value;
  if (here.name !== "login") void router.push({ name: "login", query: { redirect: here.fullPath } });
});

app.mount("#app");
