import { describe, expect, it } from "vitest";

import { dateTime, duration, exclusiveEnd, number, shortSha, utcDate } from "@/format";

describe("format (REQ-UI-01)", () => {
  it("formats durations as units in the current language", () => {
    expect(duration("2026-12-06T00:00:00Z", "2026-12-06T01:01:05Z")).toBe("1小时 1分钟 5秒");
    expect(duration("2026-12-06T00:00:00Z", "2026-12-06T00:00:00Z")).toBe("0秒");
    expect(duration(null, "2026-12-06T00:00:00Z")).toBe("");
  });

  it("moves a picked end one second on for an exclusive filter (REQ-AUD-04)", () => {
    expect(exclusiveEnd("2026-12-06T23:59:59+08:00")).toBe("2026-12-06T16:00:00.000Z");
    expect(exclusiveEnd(undefined)).toBeUndefined();
  });

  it("formats dates, numbers and shas", () => {
    expect(dateTime(null)).toBe("");
    expect(dateTime("not a date")).toBe("not a date");
    expect(dateTime("2026-12-06T08:09:10Z")).toMatch(/2026/);
    expect(number(12345)).toBe("12,345");
    expect(shortSha("0123456789abcdef")).toBe("0123456789");
    expect(shortSha(null)).toBe("");
  });
});

describe("utcDate", () => {
  it("reads an expiry as the date given, whatever the time zone", () => {
    expect(utcDate("2027-03-01T00:00:00Z")).toBe("2027/03/01");
    expect(utcDate(null)).toBe("");
  });
});
