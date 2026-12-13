import { relative, sep } from "node:path";
import { fileURLToPath, URL } from "node:url";

import vue from "@vitejs/plugin-vue";
import { ElementPlusResolver } from "unplugin-vue-components/resolvers";
import Components from "unplugin-vue-components/vite";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";

const root = fileURLToPath(new URL(".", import.meta.url));

/**
 * Writes `.vite/modules.json`: the source modules inside each output chunk. The
 * manifest lists chunks only, and a component imported by a single page is merged
 * into that page's chunk; scripts/check-bundle.mjs needs the modules themselves.
 */
function chunkModules(): Plugin {
  return {
    name: "code-syncer:chunk-modules",
    apply: "build",
    generateBundle(_options, bundle) {
      const map: Record<string, string[]> = {};
      for (const chunk of Object.values(bundle)) {
        if (chunk.type !== "chunk") continue;
        // Forward slashes on every platform: the check matches paths like src/views/...
        map[chunk.fileName] = chunk.moduleIds.map((id) =>
          relative(root, id.split("?")[0] ?? id).split(sep).join("/"),
        );
      }
      this.emitFile({ type: "asset", fileName: ".vite/modules.json", source: JSON.stringify(map) });
    },
  };
}

// The build goes into the Python package, which the Server serves (design §15.1).
const backend = process.env.CODE_SYNCER_DEV_BACKEND ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [
    vue(),
    // Element Plus on demand: each component and its styles go into the bundle of
    // the page that uses it, not into the entry (REQ-UI-01, design §15.1).
    Components({
      resolvers: [ElementPlusResolver({ importStyle: "css" })],
      dirs: [],
      dts: "src/components.d.ts",
    }),
    chunkModules(),
  ],
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  build: {
    outDir: "../src/code_syncer/server/static",
    emptyOutDir: true,
    // scripts/check-bundle.mjs reads the manifest and .vite/modules.json to check
    // what the first visit loads.
    manifest: true,
  },
  server: {
    proxy: { "/api": backend },
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.ts"],
    // Components import Element Plus styles on demand; let Vite handle those CSS files.
    server: { deps: { inline: ["element-plus"] } },
  },
});
