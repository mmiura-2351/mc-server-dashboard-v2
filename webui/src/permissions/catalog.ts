/**
 * Permission code catalog (WEBUI_SPEC.md 2.2).
 *
 * The community axis is the 35-code set assignable to roles / grants. The
 * platform axis is flag-driven (not assignable to roles), and the API leaves
 * its codes out of the caller's effective set (`read_my_permissions.py`), so
 * `can()` answers false for each: gate on `is_platform_admin` instead.
 *
 * Codes are typed as a string-literal union rather than bare `string` so a typo
 * in a `can()` call fails typecheck. The community-axis codes additionally have
 * a runtime listing grouped by family (`COMMUNITY_PERMISSION_FAMILIES`), which
 * the role/grant editors build their choices from.
 */

/**
 * Community-axis codes grouped by family, in the order the role matrix renders
 * them. The `CommunityPermissionCode` union is derived from it, so the two
 * cannot drift.
 */
export const COMMUNITY_PERMISSION_FAMILIES = [
  {
    family: "server",
    codes: [
      "server:create",
      "server:read",
      "server:update",
      "server:delete",
      "server:start",
      "server:stop",
      "server:restart",
      "server:command",
    ],
  },
  {
    family: "file",
    codes: ["file:read", "file:edit", "file:history", "file:rollback"],
  },
  {
    family: "backup",
    codes: [
      "backup:create",
      "backup:read",
      "backup:restore",
      "backup:delete",
      "backup:schedule",
    ],
  },
  {
    family: "schedule",
    codes: ["schedule:read", "schedule:manage"],
  },
  {
    family: "member",
    codes: ["member:read", "member:add", "member:remove"],
  },
  {
    family: "role",
    codes: ["role:read", "role:manage"],
  },
  {
    family: "grant",
    codes: ["grant:read", "grant:manage"],
  },
  {
    family: "group",
    codes: ["group:read", "group:manage"],
  },
  {
    family: "community",
    codes: ["community:read", "community:update", "community:delete"],
  },
  {
    family: "plugin",
    codes: ["plugin:read", "plugin:manage"],
  },
  {
    family: "audit",
    codes: ["audit:read"],
  },
  {
    family: "session",
    codes: ["session:read"],
  },
] as const;

/** Community-axis codes. */
export type CommunityPermissionCode =
  (typeof COMMUNITY_PERMISSION_FAMILIES)[number]["codes"][number];

/** Platform-axis codes (flag-driven, not assignable to roles). */
export type PlatformPermissionCode =
  "worker:manage" | "community:provision" | "platform:monitor";

/** Every permission code, of either axis. */
export type PermissionCode = CommunityPermissionCode | PlatformPermissionCode;

/**
 * Runtime list of the community-axis codes.
 */
export const COMMUNITY_PERMISSION_CODES: readonly CommunityPermissionCode[] =
  COMMUNITY_PERMISSION_FAMILIES.flatMap((f) => f.codes);
