import type { Role } from "@/api/types";

// Each role can do everything the roles below it can (design §5.1).
const RANK: Record<Role, number> = { viewer: 0, operator: 1, maintainer: 2, owner: 3 };

export const ROLES: readonly Role[] = ["owner", "maintainer", "operator", "viewer"];

export function atLeast(role: Role | null | undefined, min: Role): boolean {
  return role != null && RANK[role] >= RANK[min];
}
