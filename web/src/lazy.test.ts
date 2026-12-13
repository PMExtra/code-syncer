import { describe, expect, it, vi } from "vitest";

import { clearReloadMark, isChunkLoadError, reloadForNewAssets, takeReloadNotice } from "@/lazy";

// Per-feature bundles must survive a Server upgrade that removes old chunks.
describe("isChunkLoadError (REQ-UI-01)", () => {
  it.each([
    "Failed to fetch dynamically imported module: https://x/assets/JobView-1.js",
    "Importing a module script failed.",
    "error loading dynamically imported module",
    "Unable to preload CSS for /assets/css-1.css",
  ])("recognizes %s", (message) => {
    expect(isChunkLoadError(new TypeError(message))).toBe(true);
  });

  it("ignores other errors", () => {
    expect(isChunkLoadError(new Error("x is undefined"))).toBe(false);
    expect(isChunkLoadError("Failed to fetch dynamically imported module")).toBe(false);
  });
});

describe("reloadForNewAssets (REQ-UI-01)", () => {
  it("reloads once per build and target; the same target failing again shows the error", () => {
    const reload = vi.fn();
    const storage = window.sessionStorage;
    storage.clear();
    expect(reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-1")).toBe(true);
    expect(reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-1")).toBe(false);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("reloads again after an upgrade, or for another target", () => {
    const reload = vi.fn();
    const storage = window.sessionStorage;
    storage.clear();
    reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-1");
    expect(reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-2")).toBe(true);
    expect(reloadForNewAssets("/t/a/runs", reload, storage, "build-2")).toBe(true);
    expect(reload).toHaveBeenCalledTimes(3);
  });

  it("does not reload when the browser blocks storage", () => {
    const reload = vi.fn();
    const blocked = {
      getItem: () => {
        throw new DOMException("blocked", "SecurityError");
      },
      setItem: () => undefined,
      removeItem: () => undefined,
    };
    expect(reloadForNewAssets("/t/a/jobs/1", reload, blocked, "build-1")).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });
});

describe("clearReloadMark (REQ-UI-01)", () => {
  it("lets the target reload again once it has loaded", () => {
    const reload = vi.fn();
    const storage = window.sessionStorage;
    storage.clear();
    reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-1");
    clearReloadMark("/t/a/runs", storage, "build-1");
    expect(reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-1")).toBe(false);
    clearReloadMark("/t/a/jobs/1", storage, "build-1");
    expect(reloadForNewAssets("/t/a/jobs/1", reload, storage, "build-1")).toBe(true);
  });

  it("still reloads, without the notice, when storage is too full for it", () => {
    const store = new Map<string, string>();
    const full = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => {
        if (store.size > 0) throw new DOMException("full", "QuotaExceededError");
        store.set(k, v);
      },
      removeItem: (k: string) => void store.delete(k),
    };
    const reload = vi.fn();
    expect(reloadForNewAssets("/t/a/jobs/1", reload, full, "build-1")).toBe(true);
    expect(reload).toHaveBeenCalledOnce();
    expect(takeReloadNotice("/t/a", full)).toBeNull();
  });
});

describe("takeReloadNotice (REQ-UI-01)", () => {
  it("names the target once after a reload that landed elsewhere", () => {
    const storage = window.sessionStorage;
    storage.clear();
    expect(takeReloadNotice("/t/a", storage)).toBeNull();
    reloadForNewAssets("/t/a/jobs/1", vi.fn(), storage, "build-1");
    expect(takeReloadNotice("/t/a", storage)).toBe("/t/a/jobs/1");
    expect(takeReloadNotice("/t/a", storage)).toBeNull();
  });

  it("stays quiet when the reload already shows the target", () => {
    const storage = window.sessionStorage;
    storage.clear();
    reloadForNewAssets("/t/a/jobs/1", vi.fn(), storage, "build-1");
    expect(takeReloadNotice("/t/a/jobs/1", storage)).toBeNull();
  });
});
