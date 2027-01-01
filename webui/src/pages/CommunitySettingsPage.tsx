import { useQuery } from "@tanstack/react-query";
import { type RefObject, useState } from "react";
import { Link, useParams } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import { CommunityPageTitle, PageTitle } from "../components/PageTitle.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";
import { PermissionsNotLoaded } from "../permissions/PermissionsNotLoaded.tsx";
import { type Permissions, usePermissions } from "../permissions/useCan.ts";
import { classifyQueryResult } from "../queryState.ts";
import { dashboardPath } from "../routes.ts";
import { CommunityAuditTab } from "./CommunityAuditTab.tsx";
import { CommunityGeneralTab } from "./CommunityGeneralTab.tsx";
import { CommunityGrantsTab } from "./CommunityGrantsTab.tsx";
import { CommunityGroupsTab } from "./CommunityGroupsTab.tsx";
import { CommunityMembersTab } from "./CommunityMembersTab.tsx";
import { CommunityRolesTab } from "./CommunityRolesTab.tsx";
import { handleTabKeyDown, panelId, tabId, useTabHash } from "./urlState.ts";
import { useGone } from "./useGone.ts";
import { useMountedRef } from "./useMountedRef.ts";

// Tab order mirrors the mockup (docs/ui/mockup/community-settings.html).
const TABS = [
  "members",
  "roles",
  "grants",
  "groups",
  "audit",
  "general",
] as const;
type Tab = (typeof TABS)[number];

const TAB_LABEL: Record<Tab, TranslationKey> = {
  members: "communitySettings.tab.members",
  roles: "communitySettings.tab.roles",
  grants: "communitySettings.tab.grants",
  groups: "communitySettings.tab.groups",
  audit: "communitySettings.tab.audit",
  general: "communitySettings.tab.general",
};

export function CommunitySettingsPage() {
  const { cid } = useParams();
  if (cid === undefined) {
    return null;
  }
  // Keyed by the community, so a tab's state, and a delete still in flight,
  // belong to one community.
  return <Community key={cid} communityId={cid} />;
}

function Community({ communityId }: { communityId: string }) {
  const { communities } = useActiveCommunity();
  // Held here and not in what the page shows: during a delete the list may drop
  // the community first, and the page, still open, says that it is not found.
  const pageMounted = useMountedRef();
  // As on the dashboard, a community not in the caller's list is not found. A
  // deleted one may still be cached, so its own query does not say.
  if (
    communities !== undefined &&
    !communities.some((c) => c.id === communityId)
  ) {
    return <NotFound />;
  }
  return <Loaded communityId={communityId} pageMounted={pageMounted} />;
}

function NotFound() {
  return (
    <div className="empty">
      <PageTitle page={t("community.notFound.title")} />
      <div className="big">{t("community.notFound.title")}</div>
      <p className="sub">{t("community.notFound.body")}</p>
    </div>
  );
}

function Loaded({
  communityId,
  pageMounted,
}: {
  communityId: string;
  pageMounted: RefObject<boolean>;
}) {
  const permissions = usePermissions();
  const { communities, communitiesError } = useActiveCommunity();
  // Active tab lives in the URL hash so Back walks the tab history; #members is
  // the default and keeps a clean URL.
  const [tab, setTab] = useTabHash(TABS);
  const query = useQuery({
    queryKey: ["communities", communityId],
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}", {
          community_id: communityId,
        }),
        { signal },
      ),
  });

  const notFound = useGone(["communities", communityId]);
  // The read needs `community:read`, which a member may lack beside permissions
  // that open a tab. The caller's own list then gives the community. Kept once
  // known: a read sent again clears the query's error until it is answered, and
  // the tab, with a dialog open in it, must stay.
  const [denied, setDenied] = useState(false);
  if (
    !denied &&
    query.error instanceof ApiError &&
    query.error.status === 403
  ) {
    setDenied(true);
  }
  const queryState = classifyQueryResult(
    denied && query.data === undefined
      ? {
          data: communities?.find((c) => c.id === communityId),
          isError: communitiesError,
        }
      : query,
  );

  if (notFound) {
    return <NotFound />;
  }
  if (queryState.kind === "pending") {
    return (
      <>
        <CommunityPageTitle
          communityId={communityId}
          page={t("nav.settings")}
        />
        <p className="sub">{t("communitySettings.loading")}</p>
      </>
    );
  }
  // Any other error only when there is nothing to show: a failed refetch keeps
  // `data`, so the cached page keeps rendering.
  if (queryState.kind === "error") {
    return (
      <>
        <CommunityPageTitle
          communityId={communityId}
          page={t("nav.settings")}
        />
        <p className="field-error">{t("communitySettings.loadError")}</p>
      </>
    );
  }

  const community = queryState.data;
  return (
    <>
      <CommunityPageTitle
        communityId={communityId}
        page={t("nav.settings")}
        tab={tab === TABS[0] ? undefined : t(TAB_LABEL[tab])}
      />
      <div className="page-head">
        <div>
          <div className="breadcrumbs">
            <Link to={dashboardPath(communityId)}>
              {t("communitySettings.breadcrumb")}
            </Link>{" "}
            / {community.name}
          </div>
          <h1 className="detail-title">{community.name}</h1>
        </div>
      </div>
      <div className="tabs" role="tablist">
        {TABS.map((name) => (
          <button
            key={name}
            id={tabId("cs", name)}
            type="button"
            role="tab"
            aria-selected={tab === name}
            aria-controls={panelId("cs", name)}
            tabIndex={tab === name ? 0 : -1}
            className={`tab${tab === name ? " active" : ""}`}
            onClick={() => setTab(name)}
            onKeyDown={(e) => handleTabKeyDown(e, TABS, tab, setTab, "cs")}
          >
            {t(TAB_LABEL[name])}
          </button>
        ))}
      </div>
      <div
        role="tabpanel"
        id={panelId("cs", tab)}
        aria-labelledby={tabId("cs", tab)}
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a focusable tabpanel is the APG tabs pattern itself; the rule has no role exception (eslint-jsx-a11y exempts role="tabpanel" by default).
        tabIndex={0}
      >
        <TabContent
          tab={tab}
          communityId={communityId}
          community={community}
          permissions={permissions}
          pageMounted={pageMounted}
        />
      </div>
    </>
  );
}

function TabContent({
  tab,
  communityId,
  community,
  permissions,
  pageMounted,
}: {
  tab: Tab;
  communityId: string;
  community: { id: string; name: string };
  permissions: Permissions;
  pageMounted: RefObject<boolean>;
}) {
  // General shows the community whatever the permission set, and holds its
  // controls until a loaded set allows them. Every other tab is nothing but what
  // the set lets the caller read or manage, so it waits for a loaded set.
  if (tab === "general") {
    return (
      <CommunityGeneralTab
        community={community}
        permissions={permissions}
        pageMounted={pageMounted}
      />
    );
  }
  if (permissions.status !== "loaded") {
    return (
      <PermissionsNotLoaded
        permissions={permissions}
        loading={t("communitySettings.loading")}
      />
    );
  }
  const { can } = permissions;
  switch (tab) {
    case "members":
      return can("member:read") ? (
        <CommunityMembersTab communityId={communityId} can={can} />
      ) : (
        <p className="field-error">{t("permissions.denied")}</p>
      );
    case "roles":
      return can("role:read") ? (
        <CommunityRolesTab communityId={communityId} can={can} />
      ) : (
        <p className="field-error">{t("permissions.denied")}</p>
      );
    case "grants":
      return can("grant:read") ? (
        <CommunityGrantsTab communityId={communityId} can={can} />
      ) : (
        <p className="field-error">{t("permissions.denied")}</p>
      );
    case "groups":
      return can("group:read") ? (
        <CommunityGroupsTab communityId={communityId} can={can} />
      ) : (
        <p className="field-error">{t("permissions.denied")}</p>
      );
    case "audit":
      return <CommunityAuditTab communityId={communityId} can={can} />;
  }
}
