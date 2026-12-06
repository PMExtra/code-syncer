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

/** GitLab tokens are inspected, and must pass before they are saved (UX-CRED-04). */
export function needsInspection(server: TeamGitServer | undefined, kind: CredentialKind): boolean {
  return server?.provider === "gitlab" && kind === "token";
}

/** The scopes to suggest for the team's access to the server (UX-CRED-06). */
export function suggestedScopes(access: Access | undefined): string[] {
  if (access === "write") return ["write_repository", "self_rotate"];
  if (access === "read") return ["read_repository", "self_rotate"];
  return [];
}

/** Servers a credential can be bound to: read access or more (REQ-SRV-03). */
export function serverUsable(server: TeamGitServer): boolean {
  return server.access === "read" || server.access === "write";
}

/** GitLab tokens stop working at the start of their expiry date in UTC, as the Server reads it. */
export function expiryFromDate(date: string | null): string | null {
  return date ? `${date}T00:00:00Z` : null;
}
