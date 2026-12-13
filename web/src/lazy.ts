// Code loaded on demand (REQ-UI-01, design §15.1) can be missing after the Server
// is upgraded: the asset names carry content hashes and the old files are gone.
import { ElMessage } from "element-plus";
import { type Component, defineAsyncComponent } from "vue";
import type { Router } from "vue-router";

import LoadFailed from "@/components/LoadFailed.vue";
import { i18n } from "@/i18n";

const RELOADED_KEY = "code-syncer.asset-reload";
const NOTICE_KEY = "code-syncer.asset-reload-notice";

/** The built entry script's URL: its content hash changes with the build. Empty in development. */
function currentBuild(): string {
  return document.querySelector<HTMLScriptElement>('script[type="module"][src*="/assets/"]')?.src ?? "";
}

/** Whether an error comes from loading a chunk, not from the page's own code. */
export function isChunkLoadError(error: unknown): boolean {
  return (
    error instanceof Error &&
    /dynamically imported module|Importing a module script failed|Unable to preload/i.test(error.message)
  );
}

/**
 * Reloads the current page to pick up the new assets, once per build and failing
 * target: when the same target fails again in the same build, a reload does not help,
 * and it returns false instead of looping. Reaching the target clears the mark, and a
 * later upgrade makes a new build, so later failures reload again.
 *
 * The page reloads where it is rather than at the target: the router does not tell
 * whether the failed navigation was a push or a replace, so going to the target could
 * leave the history wrong. After the reload a notice asks the user to open it again.
 */
export function reloadForNewAssets(
  target: string,
  reload: () => void = () => window.location.reload(),
  storage: Pick<Storage, "getItem" | "setItem"> = window.sessionStorage,
  build: string = currentBuild(),
): boolean {
  const mark = `${build} ${target}`;
  try {
    if (storage.getItem(RELOADED_KEY) === mark) return false;
    storage.setItem(RELOADED_KEY, mark);
  } catch {
    return false; // storage blocked or full: without the mark a reload could loop
  }
  try {
    storage.setItem(NOTICE_KEY, target);
  } catch {
    // the notice is optional
  }
  reload();
  return true;
}

/** Forgets the reload for `target` once it has loaded, so a later failure reloads again. */
export function clearReloadMark(
  target: string,
  storage: Pick<Storage, "getItem" | "removeItem"> = window.sessionStorage,
  build: string = currentBuild(),
): void {
  try {
    if (storage.getItem(RELOADED_KEY) === `${build} ${target}`) storage.removeItem(RELOADED_KEY);
  } catch {
    // storage blocked: nothing was marked
  }
}

/**
 * The target that could not be opened, when this page load comes from such a reload
 * and shows another page; once only.
 */
export function takeReloadNotice(
  here: string,
  storage: Pick<Storage, "getItem" | "removeItem"> = window.sessionStorage,
): string | null {
  try {
    const target = storage.getItem(NOTICE_KEY);
    storage.removeItem(NOTICE_KEY);
    return target !== null && target !== here ? target : null;
  } catch {
    return null;
  }
}

/** A page part loaded when first shown; a failed load says so instead of staying blank. */
export function lazyComponent(loader: () => Promise<Component | { default: Component }>): Component {
  return defineAsyncComponent({ loader, errorComponent: LoadFailed });
}

/** Reloads the page when a route's code cannot be loaded. */
export function reloadOnChunkError(router: Router): void {
  // Decided on the page actually shown after redirects; a failed first navigation
  // rejects here and shows its own error instead.
  router.isReady().then(
    () => {
      if (takeReloadNotice(router.currentRoute.value.fullPath)) ElMessage.info(i18n.global.t("app.reloaded"));
    },
    () => void takeReloadNotice(""), // the notice is used up either way
  );
  router.afterEach((to, _from, failure) => {
    if (!failure) clearReloadMark(to.fullPath);
  });
  router.onError((error, to) => {
    if (!isChunkLoadError(error)) return;
    if (!reloadForNewAssets(to.fullPath)) ElMessage.error(i18n.global.t("app.loadFailed"));
  });
}
