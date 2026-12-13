import { describe, expect, it } from "vitest";

import { CREDENTIAL_EVENTS, eventsFor, parseHosts, SIGNED_KINDS } from "./notify";

describe("notify (ADR-0021)", () => {
  it("parses the allowed hosts, one per line or comma separated", () => {
    expect(parseHosts(" qyapi.weixin.qq.com\n*.Example.com, oapi.dingtalk.com\n\nqyapi.weixin.qq.com ")).toEqual([
      "qyapi.weixin.qq.com",
      "*.example.com",
      "oapi.dingtalk.com",
    ]);
    expect(parseHosts("  \n")).toEqual([]);
  });

  it("does not sign WeCom messages, whose key is in the URL (REQ-NTF-01)", () => {
    expect(SIGNED_KINDS).not.toContain("wecom");
  });

  it("offers credential events to team-wide subscriptions only (design §13.3)", () => {
    expect(eventsFor(true)).toEqual(expect.arrayContaining(CREDENTIAL_EVENTS));
    expect(eventsFor(false).some((e) => CREDENTIAL_EVENTS.includes(e))).toBe(false);
    expect(eventsFor(false)).toContain("run_failed");
  });
});
