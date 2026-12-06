import { describe, expect, it } from "vitest";

import { safeRedirect } from "@/navigation";

describe("safeRedirect", () => {
  it("keeps paths of this app", () => {
    expect(safeRedirect("/t/alpha/runs?x=1")).toBe("/t/alpha/runs?x=1");
  });

  it("refuses anything that leaves the app", () => {
    for (const value of ["https://evil.example", "//evil.example", "/\\evil.example", "", null, ["/a"]]) {
      expect(safeRedirect(value)).toBe("/");
    }
  });
});
