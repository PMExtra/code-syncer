// The credential form's rules (interaction UX-CRED-*, design §15.1).
import type { Access, CredentialKind, TeamGitServer } from "@/api/types";

/** Shorter secrets are not real tokens: not inspected, not saved (UX-CRED-03). */
export const MIN_SECRET_BYTES = 12;

export function secretBytes(secret: string): number {
  return new TextEncoder().encode(secret).length;
}

export function secretTooShort(secret: string): boolean {
  return secretBytes(secret) < MIN_SECRET_BYTES;
}

/** Whether API integration can be turned on: tokens on platforms with an API (ADR-0020). */
export function apiCapable(server: TeamGitServer | undefined, kind: CredentialKind): boolean {
  return server?.api_capable === true && kind === "token";
}

/** The scopes to suggest: the full API with integration, else what git needs (UX-CRED-06). */
export function suggestedScopes(access: Access | undefined, api: boolean): string[] {
  if (api) return ["api"];
  if (access === "write") return ["write_repository"];
  if (access === "read") return ["read_repository"];
  return [];
}

/** The scope that turns API integration on (design §11.1). */
export const API_SCOPE = "api";

/** SSH keys go over SSH, the rest over HTTP(S): the server needs that address (ADR-0022). */
export function kindAvailable(server: TeamGitServer | undefined, kind: CredentialKind): boolean {
  if (!server) return true;
  return kind === "ssh_key" ? server.ssh_url !== null : server.http_url !== null;
}

/** Servers a credential can be bound to: read access or more (REQ-SRV-03). */
export function serverUsable(server: TeamGitServer): boolean {
  return server.access === "read" || server.access === "write";
}

// Days before the expiry a reminder goes out (design §11.2).
export const DEFAULT_REMINDER_DAYS = 15;

/** GitLab tokens stop working at the start of their expiry date in UTC, as the Server reads it. */
export function expiryFromDate(date: string | null): string | null {
  return date ? `${date}T00:00:00Z` : null;
}
