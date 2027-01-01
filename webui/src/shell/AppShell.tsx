import { useQuery } from "@tanstack/react-query";
import { Suspense } from "react";
import { Link, NavLink, Outlet, useNavigate } from "react-router";
import { api } from "../api/client.ts";
import type { components } from "../api/schema";
import { useCurrentUser } from "../auth/useCurrentUser.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import {
  getLanguage,
  type Language,
  setLanguage,
  type TranslationKey,
  t,
} from "../i18n/index.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";
import { usePermissions } from "../permissions/useCan.ts";
import { classifyQueryResult } from "../queryState.ts";
import { dashboardPath, LANDING_PATH } from "../routes.ts";

// Authenticated shell chrome: left nav (community scope + admin group) and a
// top bar (community switcher + user menu) (WEBUI_SPEC.md Section 5). The
// community scope resolves from the active community; the switcher lists the
// caller's communities and switching navigates to that community's dashboard.

interface NavSpec {
  to: string;
  icon: string;
  labelKey: TranslationKey;
}

// Community-scoped nav for the community `cid`. Create server is listed only
// for a member with `server:create` (WEBUI_SPEC.md 7.3).
function communityNav(cid: string, canCreate: boolean): NavSpec[] {
  const base = dashboardPath(cid);
  const create: NavSpec[] = canCreate
    ? [{ to: `${base}/servers/new`, icon: "+", labelKey: "nav.createServer" }]
    : [];
  return [
    { to: base, icon: "▦", labelKey: "nav.dashboard" },
    ...create,
    { to: `${base}/settings`, icon: "⚙", labelKey: "nav.settings" },
  ];
}

const adminNav: NavSpec[] = [
  { to: "/admin", icon: "◎", labelKey: "nav.adminOverview" },
  { to: "/admin/users", icon: "👤", labelKey: "nav.adminUsers" },
  { to: "/admin/communities", icon: "▣", labelKey: "nav.adminCommunities" },
  { to: "/admin/workers", icon: "🖧", labelKey: "nav.adminWorkers" },
  { to: "/admin/versions", icon: "⬇", labelKey: "nav.adminVersions" },
  { to: "/admin/audit", icon: "≡", labelKey: "nav.adminAudit" },
];

function NavItem({ to, icon, labelKey }: NavSpec) {
  return (
    <NavLink
      to={to}
      end
      className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}
      aria-label={t(labelKey)}
    >
      <span className="ico" aria-hidden="true">
        {icon}
      </span>
      <span className="label">{t(labelKey)}</span>
    </NavLink>
  );
}

// Top-bar switcher: lists the caller's communities and switches the active one.
// While the list is loading, or when it is empty, a non-interactive label
// stands in its place.
function CommunitySwitcher() {
  const {
    communityId,
    communities,
    communitiesError,
    communitiesFetching,
    refetchCommunities,
  } = useActiveCommunity();
  const navigate = useNavigate();
  const resultState = classifyQueryResult({
    data: communities,
    isError: communitiesError,
  });

  if (resultState.kind === "error") {
    return (
      <div className="community-switcher" role="alert">
        {t("shell.communitiesError")}{" "}
        <ActionButton
          type="button"
          onClick={refetchCommunities}
          disabled={communitiesFetching}
        >
          {t("shell.communitiesRetry")}
        </ActionButton>
      </div>
    );
  }

  if (resultState.kind === "pending") {
    return (
      <div className="community-switcher" aria-busy="true">
        {t("auth.loading")}
      </div>
    );
  }

  if (resultState.data.length === 0) {
    return (
      <div className="community-switcher no-community">
        {t("shell.noCommunity")}
      </div>
    );
  }

  return (
    <select
      className="community-switcher"
      aria-label={t("shell.switchCommunity")}
      value={communityId ?? ""}
      // The URL then selects the community (ActiveCommunityProvider), so a
      // navigation the user calls off, to keep a draft, leaves it as it was.
      onChange={(e) => navigate(dashboardPath(e.target.value))}
    >
      {resultState.data.map((c) => (
        <option key={c.id} value={c.id}>
          {c.name}
        </option>
      ))}
    </select>
  );
}

// Top-bar language selector. Switching persists the choice and re-renders the
// app in place against the new dictionary (see i18n/index).
function LanguageSwitcher() {
  return (
    <select
      className="community-switcher lang-switcher"
      aria-label={t("shell.language")}
      value={getLanguage()}
      onChange={(e) => setLanguage(e.target.value as Language)}
    >
      <option value="en">{t("shell.language.en")}</option>
      <option value="ja">{t("shell.language.ja")}</option>
    </select>
  );
}

// The message the storage banner shows at each capacity level, with the
// threshold it names, or null where it shows none. Keyed by the API's level
// enum, so a new level fails typecheck until it is given an entry here.
const STORAGE_BANNER: Record<
  components["schemas"]["CapacityLevel"],
  {
    message: TranslationKey;
    percent: "warn_below_percent" | "refuse_below_percent";
  } | null
> = {
  ok: null,
  warn: { message: "shell.storageWarn", percent: "warn_below_percent" },
  low: { message: "shell.storageLow", percent: "refuse_below_percent" },
  unknown: null,
};

// The store's free space, on every page, for platform admins only (WEBUI_SPEC.md
// 6.12). It shares the Overview's Storage tile query. A failed request hides
// it, even with an earlier answer cached.
function StorageBanner() {
  const capacity = useQuery({
    queryKey: ["storage", "capacity"],
    queryFn: ({ signal }) => api.get("/api/storage/capacity", { signal }),
    refetchInterval: 60_000,
  });
  if (capacity.isError || capacity.data === undefined) {
    return null;
  }
  const banner = STORAGE_BANNER[capacity.data.level];
  if (!banner) {
    return null;
  }
  return (
    <div className="storage-banner" role="alert">
      {t(banner.message, { percent: capacity.data[banner.percent] })}{" "}
      <Link to="/admin">{t("shell.storageBannerLink")}</Link>
    </div>
  );
}

export function AppShell() {
  const { communityId, communities } = useActiveCommunity();
  // Hidden until a loaded set allows it: while the set loads, and after a failed
  // read, until a read succeeds.
  const permissions = usePermissions();
  const canCreate =
    permissions.status === "loaded" && permissions.can("server:create");
  // The admin nav group renders only for platform admins. Same shared
  // current-user query the admin-route guard reads, so there is one fetch.
  const isAdmin = useCurrentUser().data?.is_platform_admin === true;

  return (
    <div className="shell">
      <aside className="sidebar">
        <Link className="brand" to={LANDING_PATH} aria-label={t("app.title")}>
          <span className="cube" aria-hidden="true" />
          <span className="label">{t("app.title")}</span>
        </Link>
        <nav className="nav-group">
          <div className="nav-label">{t("nav.community")}</div>
          {/* Nothing until the list loads: the top bar's switcher shows the
              loading line, or the load error with a Retry. */}
          {communityId !== null
            ? communityNav(communityId, canCreate).map((item) => (
                <NavItem key={item.to} {...item} />
              ))
            : communities !== undefined && (
                <div className="nav-hint">{t("shell.noCommunities")}</div>
              )}
        </nav>
        <nav className="nav-group">
          <div className="nav-label">{t("nav.sharedResources")}</div>
          <NavItem
            to="/resource-packs"
            icon="📦"
            labelKey="nav.resourcePacks"
          />
        </nav>
        {isAdmin && (
          <nav className="nav-group">
            <div className="nav-label">{t("nav.admin")}</div>
            {adminNav.map((item) => (
              <NavItem key={item.to} {...item} />
            ))}
          </nav>
        )}
      </aside>
      <div className="main">
        <header className="topbar">
          <CommunitySwitcher />
          <div className="spacer" />
          <LanguageSwitcher />
          <NavLink
            className="user-menu"
            to="/account"
            aria-label={t("shell.account")}
          >
            <span className="avatar" aria-hidden="true">
              A
            </span>
            <span className="label">{t("shell.account")}</span>
          </NavLink>
        </header>
        {/* Mounted only once the admin flag is known, so a non-admin never
            requests the [A] endpoint. */}
        {isAdmin && <StorageBanner />}
        <main className="content">
          {/* The lazy-route Suspense boundary lives here, around <Outlet>, so a
              not-yet-cached page chunk suspends only the content area: the
              sidebar/top bar stay mounted instead of the whole shell flashing
              through the app-level fallback. The fallback mirrors App's
              SessionLoading. */}
          <Suspense
            fallback={
              <div className="auth-wrap" role="status">
                <PageTitle />
                {t("auth.loading")}
              </div>
            }
          >
            <Outlet />
          </Suspense>
        </main>
      </div>
    </div>
  );
}
