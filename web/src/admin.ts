// Pure rules behind the platform administration pages (design §5.3).
import type { FlowPolicy } from "@/api/admin";

export type FlowCell = { policy: "allow" | "deny" | null; effective: "allow" | "deny"; id?: string };

/** The flow between two zones: the configured policy, else allow within a zone and deny across. */
export function flowCell(policies: FlowPolicy[], source: string, target: string): FlowCell {
  const found = policies.find((p) => p.source_zone_id === source && p.target_zone_id === target);
  if (found) return { policy: found.policy, effective: found.policy, id: found.id };
  return { policy: null, effective: source === target ? "allow" : "deny" };
}
