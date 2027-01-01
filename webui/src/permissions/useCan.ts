/**
 * Permission hook (WEBUI_SPEC.md 7.3).
 *
 * `usePermissions()` says where the active community's permission set stands:
 * still loading, failed to load, or loaded. Only a loaded set carries the
 * `can(code, { serverId? })` resolver, so no caller can read a denial into a set
 * that is not known yet.
 */

import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { useSession } from "../auth/SessionProvider.tsx";
import { useActiveCommunity } from "./ActiveCommunityProvider.tsx";
import { capabilitiesKey, fetchCapabilities } from "./capabilities.ts";
import type { PermissionCode } from "./catalog.ts";
import { type ResourceRef, resolvePermission } from "./resolve.ts";

export type Can = (code: PermissionCode, resource?: ResourceRef) => boolean;

export type Permissions =
  | { status: "loading" }
  | { status: "failed"; retry: () => void }
  | { status: "loaded"; can: Can };

/**
 * The active community's permission set. Loading also covers no active
 * community, where nothing is fetched. A failed refetch keeps the set it had.
 */
export function usePermissions(): Permissions {
  const { status } = useSession();
  const { communityId } = useActiveCommunity();
  const { data, isError, refetch } = useQuery({
    queryKey: capabilitiesKey(communityId ?? ""),
    queryFn: ({ signal }) => fetchCapabilities(communityId as string, signal),
    enabled: status === "signed-in" && communityId !== null,
  });
  const can = useMemo<Can | undefined>(
    () =>
      data === undefined
        ? undefined
        : (code, resource) => resolvePermission(data, code, resource),
    [data],
  );
  if (can !== undefined) {
    return { status: "loaded", can };
  }
  if (isError) {
    return {
      status: "failed",
      retry: () => {
        void refetch();
      },
    };
  }
  return { status: "loading" };
}
