import { describe, expect, it, vi } from "vitest";

import type { Page } from "@/api/types";
import { usePaged } from "@/composables/paged";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

describe("usePaged", () => {
  it("appends the next page from the cursor", async () => {
    const fetch = vi.fn(async (cursor: string | null): Promise<Page<number>> =>
      cursor === null ? { items: [1, 2], next_cursor: "c1" } : { items: [3], next_cursor: null },
    );
    const list = usePaged(fetch);
    await list.reload();
    await list.more();
    expect(list.items.value).toEqual([1, 2, 3]);
    expect(fetch.mock.calls.map((c) => c[0])).toEqual([null, "c1"]);
    await list.more(); // no cursor left: nothing to fetch
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("drops the old cursor while a reload is in flight", async () => {
    const pending = deferred<Page<number>>();
    const fetch = vi
      .fn<(cursor: string | null) => Promise<Page<number>>>()
      .mockResolvedValueOnce({ items: [1], next_cursor: "old" })
      .mockReturnValueOnce(pending.promise);
    const list = usePaged(fetch);
    await list.reload();
    const reloading = list.reload();
    expect(list.cursor.value).toBeNull();
    await list.more(); // the old filter's cursor must not be sent
    expect(fetch).toHaveBeenCalledTimes(2);
    pending.resolve({ items: [9], next_cursor: null });
    await reloading;
    expect(list.items.value).toEqual([9]);
  });
});
