import { describe, expect, it } from "vitest";

import { atLeast } from "@/roles";

describe("atLeast", () => {
  it("orders the roles of design §5.1", () => {
    expect(atLeast("owner", "maintainer")).toBe(true);
    expect(atLeast("maintainer", "maintainer")).toBe(true);
    expect(atLeast("operator", "maintainer")).toBe(false);
    expect(atLeast("viewer", "operator")).toBe(false);
    expect(atLeast(null, "viewer")).toBe(false);
  });
});
