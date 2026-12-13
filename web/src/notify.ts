import type { ChannelKind, TeamEvent } from "@/api/types";

// Notification channels and events (REQ-NTF-01, design §13).
export const CHANNEL_KINDS: ChannelKind[] = ["webhook", "wecom", "dingtalk", "feishu"];
// Kinds that can sign what they send; WeCom has its key in the URL (design §13.3).
export const SIGNED_KINDS: ChannelKind[] = ["webhook", "dingtalk", "feishu"];
export const TEAM_EVENTS: TeamEvent[] = [
  "run_failed",
  "run_recovered",
  "ref_force_updated",
  "ref_deleted",
  "credential_invalid",
  "credential_expiring",
];
// Events of no job: subscribed to for the whole team only (design §13.3).
export const CREDENTIAL_EVENTS: TeamEvent[] = ["credential_invalid", "credential_expiring"];

/** The events a subscription may take: credential events only team-wide. */
export function eventsFor(wholeTeam: boolean): TeamEvent[] {
  return wholeTeam ? TEAM_EVENTS : TEAM_EVENTS.filter((e) => !CREDENTIAL_EVENTS.includes(e));
}

// The hosts a platform administrator allows, one per line (ADR-0021).
export function parseHosts(text: string): string[] {
  const hosts = text
    .split(/[\s,]+/)
    .map((h) => h.trim().toLowerCase())
    .filter((h) => h !== "");
  return [...new Set(hosts)];
}
