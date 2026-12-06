import { ref, type Ref } from "vue";

import type { Page } from "@/api/types";
import { errorText } from "@/i18n";

/** A keyset-paged list (design §15): load the first page, then more on demand. */
export function usePaged<T>(fetch: (cursor: string | null) => Promise<Page<T>>) {
  const items = ref<T[]>([]) as Ref<T[]>;
  const cursor = ref<string | null>(null);
  const loading = ref(false);
  const error = ref("");
  let generation = 0;

  async function load(more = false): Promise<void> {
    if (more && cursor.value === null) return;
    const mine = ++generation;
    const from = more ? cursor.value : null;
    // A reload invalidates the old cursor; this also hides "load more" meanwhile.
    if (!more) cursor.value = null;
    loading.value = true;
    error.value = "";
    try {
      const page = await fetch(from);
      if (mine !== generation) return; // a newer reload has started meanwhile
      items.value = more ? [...items.value, ...page.items] : page.items;
      cursor.value = page.next_cursor;
    } catch (exc) {
      if (mine === generation) error.value = errorText(exc);
    } finally {
      if (mine === generation) loading.value = false;
    }
  }

  return { items, cursor, loading, error, reload: () => load(false), more: () => load(true) };
}
