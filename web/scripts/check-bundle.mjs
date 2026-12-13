// Checks what a first visit loads (REQ-UI-01, design §15.1, M3 acceptance 7).
//
// For each page used to watch sync status or trigger a sync, the browser loads the
// entry and that page's chunk, each with its static imports. That set MUST NOT
// contain team configuration or platform administration code, and its gzip size
// MUST stay within the budget. Run after `vite build`; prints the measured sizes.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";

const OUT_DIR = fileURLToPath(new URL("../../src/code_syncer/server/static/", import.meta.url));

// Pages for watching status and triggering syncs, with the layouts they render in.
const FIRST_VISIT = {
  login: ["src/views/LoginView.vue"],
  password: ["src/views/PasswordView.vue"],
  home: ["src/views/HomeView.vue"],
  overview: ["src/components/AppLayout.vue", "src/views/OverviewView.vue"],
  job: ["src/components/AppLayout.vue", "src/views/JobView.vue"],
  runs: ["src/components/AppLayout.vue", "src/views/RunsView.vue"],
  run: ["src/components/AppLayout.vue", "src/views/RunView.vue"],
};

// Team configuration and platform administration: loaded only when entered.
const FORBIDDEN = [
  /^src\/views\/admin\//,
  /^src\/components\/AdminLayout\.vue$/,
  /^src\/views\/(JobEditView|CredentialsView|MembersView|AuditView|NotificationsView)\.vue$/,
  /^src\/components\/(CredentialDialog|NotifyChannelDialog|WebhookPanel|ServerSelect|SecretOnceDialog|AuditTable)\.vue$/,
];

// Largest first visit, gzip, scripts and styles together (design §15.1): the
// measured 256 kB of the job page plus headroom. Measured the same way, M2 loaded
// 400–410 kB per page; the 364 kB in the requirements is M2's entry script alone.
const BUDGET_GZIP_BYTES = 300 * 1024;

const manifest = JSON.parse(readFileSync(join(OUT_DIR, ".vite/manifest.json"), "utf8"));
// Source modules per chunk file, written by the chunk-modules plugin in vite.config.ts.
const modules = JSON.parse(readFileSync(join(OUT_DIR, ".vite/modules.json"), "utf8"));

/** Manifest keys reachable from `keys` through static imports. */
function staticClosure(keys) {
  const seen = new Set();
  const visit = (key) => {
    if (seen.has(key)) return;
    if (!manifest[key]) throw new Error(`not in the build manifest: ${key}`);
    seen.add(key);
    for (const next of manifest[key].imports ?? []) visit(next);
  };
  keys.forEach(visit);
  return seen;
}

const rawSize = (file) => readFileSync(join(OUT_DIR, file)).length;
const gzipSize = (file) => gzipSync(readFileSync(join(OUT_DIR, file))).length;
const kB = (bytes) => `${(bytes / 1024).toFixed(1)} kB`;

const entry = Object.keys(manifest).find((key) => manifest[key].isEntry);
let failed = false;
let largest = 0;
for (const [page, sources] of Object.entries(FIRST_VISIT)) {
  const keys = staticClosure([entry, ...sources]);
  const loaded = [...keys].flatMap((key) => {
    const ids = modules[manifest[key].file];
    if (!ids) throw new Error(`no module list for ${manifest[key].file}`);
    return ids;
  });
  const leaked = [...new Set(loaded)].filter((id) => FORBIDDEN.some((re) => re.test(id)));
  if (leaked.length) {
    failed = true;
    console.error(`${page}: loads configuration or administration code: ${leaked.join(", ")}`);
  }
  const files = new Set([...keys].flatMap((key) => [manifest[key].file, ...(manifest[key].css ?? [])]));
  const total = [...files].reduce((sum, file) => sum + gzipSize(file), 0);
  const raw = [...files].reduce((sum, file) => sum + rawSize(file), 0);
  largest = Math.max(largest, total);
  console.log(`${page.padEnd(9)} ${kB(total).padStart(9)} gzip ${kB(raw).padStart(9)} raw, ${files.size} files`);
}

console.log(`largest first visit ${kB(largest)} gzip, budget ${kB(BUDGET_GZIP_BYTES)}`);
if (largest > BUDGET_GZIP_BYTES) {
  failed = true;
  console.error("over budget: split the new code out of the first visit, or raise the budget in design §15.1");
}
process.exit(failed ? 1 : 0);
