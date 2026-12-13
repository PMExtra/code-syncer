import type { ChannelKind, NotifyEvent, PlatformEvent, TeamEvent } from "@/api/types";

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

export const PLATFORM_EVENTS: PlatformEvent[] = [
  "worker_offline",
  "worker_recovered",
  "worker_incompatible",
  "no_available_worker",
];

/**
 * The events a subscription may take: credential events only team-wide, platform
 * events only on platform channels (``"platform"``).
 */
export function eventsFor(scope: boolean | "platform"): NotifyEvent[] {
  if (scope === "platform") return PLATFORM_EVENTS;
  return scope ? TEAM_EVENTS : TEAM_EVENTS.filter((e) => !CREDENTIAL_EVENTS.includes(e));
}

// The hosts a platform administrator allows, one per line (ADR-0021).
export function parseHosts(text: string): string[] {
  const hosts = text
    .split(/[\s,]+/)
    .map((h) => h.trim().toLowerCase())
    .filter((h) => h !== "");
  return [...new Set(hosts)];
}
