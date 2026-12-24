// React Query keys for the platform-admin community listing. Both the admin
// Communities page and the admin Audit community picker read GET
// /api/admin/communities, with different limits: under one shared key React
// Query would serve one the other's wrong-limit data. So each builder embeds
// the full request shape, and all keep the ["admin","communities"] prefix, so a
// single invalidateQueries on it refreshes them all.
export const ADMIN_COMMUNITIES_KEY = ["admin", "communities"] as const;

export function adminCommunitiesListKey(limit: number, offset: number) {
  return [...ADMIN_COMMUNITIES_KEY, "list", { limit, offset }] as const;
}

export function adminCommunitiesPickerKey(limit: number) {
  return [...ADMIN_COMMUNITIES_KEY, "picker", { limit }] as const;
}

// One community's servers as the admin cleanup lists them, under the same
// prefix, so a server deletion's refresh of the counts refreshes it too.
export function adminCommunityServersKey(communityId: string) {
  return [...ADMIN_COMMUNITIES_KEY, "servers", communityId] as const;
}
