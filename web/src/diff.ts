// Revision diffs are computed in the browser (design §14.1): two snapshots as text, line by line.

export type DiffOp = { kind: "same" | "added" | "removed"; text: string };

/** A line diff by longest common subsequence; common head and tail are skipped first. */
export function lineDiff(before: string[], after: string[]): DiffOp[] {
  let head = 0;
  while (head < before.length && head < after.length && before[head] === after[head]) head++;
  let tail = 0;
  while (
    tail < before.length - head &&
    tail < after.length - head &&
    before[before.length - 1 - tail] === after[after.length - 1 - tail]
  ) {
    tail++;
  }
  const a = before.slice(head, before.length - tail);
  const b = after.slice(head, after.length - tail);
  // lcs[i][j]: length of the LCS of a[i:] and b[j:], kept in one flat array.
  const width = b.length + 1;
  const lcs = new Uint32Array((a.length + 1) * width);
  const at = (i: number, j: number) => lcs[i * width + j] ?? 0;
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      lcs[i * width + j] = a[i] === b[j] ? at(i + 1, j + 1) + 1 : Math.max(at(i + 1, j), at(i, j + 1));
    }
  }
  const ops: DiffOp[] = before.slice(0, head).map((text) => ({ kind: "same", text }));
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    const x = a[i];
    const y = b[j];
    if (x !== undefined && x === y) {
      ops.push({ kind: "same", text: x });
      i++;
      j++;
    } else if (y === undefined || (x !== undefined && at(i + 1, j) >= at(i, j + 1))) {
      ops.push({ kind: "removed", text: x ?? "" });
      i++;
    } else {
      ops.push({ kind: "added", text: y });
      j++;
    }
  }
  for (const text of before.slice(before.length - tail)) ops.push({ kind: "same", text });
  return ops;
}

export interface NameLookup {
  servers: Record<string, string>;
  credentials: Record<string, string>;
}

type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

function sorted(value: Json): Json {
  if (Array.isArray(value)) return value.map(sorted);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value)
        .sort()
        .map((k) => [k, sorted(value[k] ?? null)]),
    );
  }
  return value;
}

/**
 * A snapshot as readable lines: servers, credentials and target remotes by name,
 * internal ids left out, keys in a fixed order.
 */
export function snapshotLines(snapshot: Record<string, unknown>, names: NameLookup): string[] {
  const remotes = (snapshot.remotes as Record<string, Json>[] | undefined) ?? [];
  const remoteNames = Object.fromEntries(remotes.map((r) => [String(r.id), String(r.name)]));
  const readable: Record<string, Json> = { ...(snapshot as Record<string, Json>) };
  const without = (row: Record<string, Json>, ...keys: string[]) =>
    Object.fromEntries(Object.entries(row).filter(([k]) => !keys.includes(k)));
  readable.remotes = remotes.map((r) => ({
    ...without(r, "id", "git_server_id", "credential_id"),
    git_server: names.servers[String(r.git_server_id)] ?? String(r.git_server_id),
    credential: names.credentials[String(r.credential_id)] ?? String(r.credential_id),
  }));
  const rules = (snapshot.rules as Record<string, Json>[] | undefined) ?? [];
  readable.rules = rules.map((r) => ({
    ...without(r, "id", "target_remote_ids"),
    targets: Array.isArray(r.target_remote_ids)
      ? r.target_remote_ids.map((id) => remoteNames[String(id)] ?? String(id))
      : null,
  }));
  return JSON.stringify(sorted(readable), null, 2).split("\n");
}

export type DiffRow = DiffOp | { kind: "gap"; count: number };

/** Unchanged runs longer than twice the context fold into a gap. */
export function withContext(ops: DiffOp[], context = 3): DiffRow[] {
  const changed = ops.map((op) => op.kind !== "same");
  const keep = ops.map((_, i) => {
    for (let d = -context; d <= context; d++) if (changed[i + d]) return true;
    return false;
  });
  const rows: DiffRow[] = [];
  let hidden = 0;
  ops.forEach((op, i) => {
    if (keep[i]) {
      if (hidden) rows.push({ kind: "gap", count: hidden });
      hidden = 0;
      rows.push(op);
    } else {
      hidden++;
    }
  });
  if (hidden) rows.push({ kind: "gap", count: hidden });
  return rows;
}
