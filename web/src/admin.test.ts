import { describe, expect, it } from "vitest";

import type { FlowPolicy } from "@/api/admin";
import { flowCell } from "@/admin";

describe("platform administration rules", () => {
  it("defaults flows to allow within a zone and deny across (REQ-ZONE-01)", () => {
    const policies: FlowPolicy[] = [{ id: "p", source_zone_id: "a", target_zone_id: "b", policy: "allow" }];
    expect(flowCell(policies, "a", "b")).toEqual({ policy: "allow", effective: "allow", id: "p" });
    expect(flowCell(policies, "b", "a")).toEqual({ policy: null, effective: "deny" });
    expect(flowCell(policies, "a", "a")).toEqual({ policy: null, effective: "allow" });
  });
});
