import { fileURLToPath, URL } from "node:url";

import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vitest/config";

// The build goes into the Python package, which the Server serves (design §15.1).
const backend = process.env.CODE_SYNCER_DEV_BACKEND ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  build: {
    outDir: "../src/code_syncer/server/static",
    emptyOutDir: true,
    chunkSizeWarningLimit: 1500,
  },
  server: {
    proxy: { "/api": backend },
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.ts"],
  },
});
