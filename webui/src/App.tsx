import { type ReactNode, useSyncExternalStore } from "react";
import {
  createRoutesFromChildren,
  Navigate,
  Outlet,
  Route,
  useLocation,
  useRoutes,
  useSearchParams,
} from "react-router";
import { tabLoggedOutAt } from "./auth/loggedOutTab.ts";
import { useSession } from "./auth/SessionProvider.tsx";
import { useCurrentUser } from "./auth/useCurrentUser.ts";
import { ErrorBoundary } from "./components/ErrorBoundary.tsx";
import { PageTitle } from "./components/PageTitle.tsx";
import { ToastProvider } from "./components/Toast.tsx";
import { getLanguage, subscribeLanguage, t } from "./i18n/index.ts";
import { lazyRetry } from "./lazyRetry.ts";
import { LoginPage } from "./pages/LoginPage.tsx";
import { NoCommunityPage } from "./pages/NoCommunityPage.tsx";
import { NotFoundPage } from "./pages/NotFoundPage.tsx";
import { RegisterPage } from "./pages/RegisterPage.tsx";
import { useActiveCommunity } from "./permissions/ActiveCommunityProvider.tsx";
import { classifyQueryResult } from "./queryState.ts";
import {
  dashboardPath,
  expiredLoginPath,
  postLoginPath,
  safeNextPath,
} from "./routes.ts";
import { AppShell } from "./shell/AppShell.tsx";

// Route-level code splitting: the heavier authenticated pages load on demand,
// so the initial chunk does not ship every page. React.lazy needs a default
// export; these pages are named exports, so each loader re-maps the named
// export to `default`. The eagerly imported pages above stay in the initial
// chunk on purpose: the auth pages (Login/Register) and NotFoundPage are first
// paint / fallback chrome, and NoCommunityPage renders inline from Landing —
// splitting them would only add a Suspense flash before the very first screen.
const AccountPage = lazyRetry(() =>
  import("./pages/AccountPage.tsx").then((m) => ({ default: m.AccountPage })),
);
const AdminAuditPage = lazyRetry(() =>
  import("./pages/AdminAuditPage.tsx").then((m) => ({
    default: m.AdminAuditPage,
  })),
);
const AdminCommunitiesPage = lazyRetry(() =>
  import("./pages/AdminCommunitiesPage.tsx").then((m) => ({
    default: m.AdminCommunitiesPage,
  })),
);
const AdminOverviewPage = lazyRetry(() =>
  import("./pages/AdminOverviewPage.tsx").then((m) => ({
    default: m.AdminOverviewPage,
  })),
);
const AdminUsersPage = lazyRetry(() =>
  import("./pages/AdminUsersPage.tsx").then((m) => ({
    default: m.AdminUsersPage,
  })),
);
const AdminVersionsPage = lazyRetry(() =>
  import("./pages/AdminVersionsPage.tsx").then((m) => ({
    default: m.AdminVersionsPage,
  })),
);
const AdminWorkersPage = lazyRetry(() =>
  import("./pages/AdminWorkersPage.tsx").then((m) => ({
    default: m.AdminWorkersPage,
  })),
);
const CommunitySettingsPage = lazyRetry(() =>
  import("./pages/CommunitySettingsPage.tsx").then((m) => ({
    default: m.CommunitySettingsPage,
  })),
);
const DashboardPage = lazyRetry(() =>
  import("./pages/DashboardPage.tsx").then((m) => ({
    default: m.DashboardPage,
  })),
);
const ServerCreatePage = lazyRetry(() =>
  import("./pages/ServerCreatePage.tsx").then((m) => ({
    default: m.ServerCreatePage,
  })),
);
const ResourcePacksPage = lazyRetry(() =>
  import("./pages/ResourcePacksPage.tsx").then((m) => ({
    default: m.ResourcePacksPage,
  })),
);
const ServerDetailPage = lazyRetry(() =>
  import("./pages/ServerDetailPage.tsx").then((m) => ({
    default: m.ServerDetailPage,
  })),
);

// Neutral loading state shown while the session bootstraps (the session probe
// in flight). Guards hold here instead of bouncing a returning user to /login,
// which would flash a redirect before the cookie re-establishes the session.
function SessionLoading() {
  return (
    <div className="auth-wrap" role="status">
      <PageTitle />
      {t("auth.loading")}
    </div>
  );
}

// Shell routes require a session: while bootstrapping show the loading state,
// signed-out users go to /login (WEBUI_SPEC.md 7.1).
function RequireAuth({ children }: { children: ReactNode }) {
  const { status, endedBy } = useSession();
  const location = useLocation();
  if (status === "bootstrapping") {
    return <SessionLoading />;
  }
  // When a session ends, this renders before SessionProvider's own navigation
  // lands and replaces it, so it goes to the same place.
  if (status === "signed-out" && endedBy === "expired") {
    return <Navigate to={expiredLoginPath(location)} replace />;
  }
  if (status === "signed-out" && endedBy === "logout") {
    // No return target: the next user may be another one.
    return <Navigate to="/login" replace />;
  }
  if (status === "signed-out") {
    // Carry the attempted location so login can return the user there, and the
    // logout it came after, if any, so that a reload keeps it.
    return (
      <Navigate
        to="/login"
        state={{ from: location, loggedOutAt: tabLoggedOutAt() }}
        replace
      />
    );
  }
  return <>{children}</>;
}

// Auth routes are for signed-out users: while bootstrapping show the loading
// state, signed-in users are redirected away. When a deep link was stashed in
// router state, honour it here too so a sign-in completing under this guard
// lands on the requested route rather than racing LANDING_PATH.
function RequireAnon({ children }: { children: ReactNode }) {
  const { status, endedBy } = useSession();
  const { pathname, state } = useLocation();
  const { from, loggedOutAt } =
    (state as { from?: unknown; loggedOutAt?: unknown } | null) ?? {};
  const [searchParams] = useSearchParams();
  if (status === "bootstrapping") {
    return <SessionLoading />;
  }
  if (status === "signed-in") {
    // A validated `next` (the session-expiry return-to) wins over the
    // RequireAuth stash; both fall back to the post-login landing.
    const next = safeNextPath(searchParams.get("next"));
    return <Navigate to={next ?? postLoginPath(from)} replace />;
  }
  // After a logout the next user may be another one, so an entry from before it
  // gives up its return target, and its notice of an earlier expiry.
  if (
    endedBy === "logout" &&
    (from !== undefined || searchParams.has("next")) &&
    loggedOutAt !== tabLoggedOutAt()
  ) {
    return <Navigate to={pathname} replace />;
  }
  return <>{children}</>;
}

// The platform-admin area (`/admin/*`) is gated on `is_platform_admin` from the
// shared current-user query (WEBUI_SPEC.md Section 3), as a layout route
// wrapping `<Outlet/>`. While the user loads we hold on the session loading
// state, and a failed load says so with a retry; a non-admin gets a clean denied
// notice rather than a redirect — the server still enforces the truth
// (FR-AUTHZ-6).
function RequireAdmin() {
  const { data, isError, refetch } = useCurrentUser();
  const user = classifyQueryResult({ data, isError });
  if (user.kind === "pending") {
    return <SessionLoading />;
  }
  if (user.kind === "error") {
    return (
      <>
        <PageTitle />
        <p className="field-error" role="alert">
          {t("account.loadError")}{" "}
          <button type="button" className="btn" onClick={() => void refetch()}>
            {t("shell.communitiesRetry")}
          </button>
        </p>
      </>
    );
  }
  if (!user.data.is_platform_admin) {
    return (
      <div className="page-head" role="alert">
        <PageTitle page={t("admin.denied.title")} />
        <h1>{t("admin.denied.title")}</h1>
        <div className="sub">{t("admin.denied.body")}</div>
      </div>
    );
  }
  return <Outlet />;
}

// The community-agnostic landing (LANDING_PATH): once the active community
// resolves, redirect to its dashboard. While the community list is loading,
// hold on the session loading state (no flicker); a caller with no communities
// gets NoCommunityPage.
function Landing() {
  const {
    communityId,
    communities,
    communitiesError,
    communitiesFetching,
    refetchCommunities,
  } = useActiveCommunity();
  if (communityId !== null) {
    return <Navigate to={dashboardPath(communityId)} replace />;
  }
  if (communitiesError && communities === undefined) {
    return (
      <div className="auth-wrap" role="alert">
        <PageTitle />
        <div style={{ textAlign: "center" }}>
          <p>{t("shell.communitiesError")}</p>
          <button
            type="button"
            onClick={refetchCommunities}
            disabled={communitiesFetching}
          >
            {t("shell.communitiesRetry")}
          </button>
        </div>
      </div>
    );
  }
  if (communities === undefined) {
    return <SessionLoading />;
  }
  return <NoCommunityPage />;
}

// `<Routes>`, with NotFoundPage where it would render nothing. The `*` route
// below misses a path that decodes to a line terminator (`/%0A/x`):
// react-router compiles `*` to `^/(.*)$` without the dotAll flag, so `.` stops
// at LF, CR, U+2028 and U+2029, and no route matches at all.
function RoutesOrNotFound({ children }: { children: ReactNode }) {
  return useRoutes(createRoutesFromChildren(children)) ?? <NotFoundPage />;
}

// Routing mirroring the screen map (WEBUI_SPEC.md Section 5). Auth pages render
// outside the shell chrome; everything else nests under AppShell behind the
// session guard.
//
// `t()` reads a module-level dictionary, so `App` subscribes to the language: a
// switch renders it again, and with it every route element, which it builds in
// its own render. Nothing remounts, so the page keeps what is typed, open or
// still running. A component under `memo` that calls `t()` would keep the old
// text.
export function App() {
  useSyncExternalStore(subscribeLanguage, getLanguage);
  return (
    <ErrorBoundary>
      <ToastProvider>
        <RoutesOrNotFound>
          <Route
            path="/login"
            element={
              <RequireAnon>
                <LoginPage />
              </RequireAnon>
            }
          />
          <Route
            path="/register"
            element={
              <RequireAnon>
                <RegisterPage />
              </RequireAnon>
            }
          />

          <Route
            element={
              <RequireAuth>
                <AppShell />
              </RequireAuth>
            }
          >
            <Route index element={<Landing />} />
            <Route path="/communities/:cid" element={<DashboardPage />} />
            <Route
              path="/communities/:cid/servers/new"
              element={<ServerCreatePage />}
            />
            <Route
              path="/communities/:cid/servers/:sid"
              element={<ServerDetailPage />}
            />
            <Route
              path="/communities/:cid/settings"
              element={<CommunitySettingsPage />}
            />
            <Route path="/account" element={<AccountPage />} />
            <Route path="/resource-packs" element={<ResourcePacksPage />} />

            <Route element={<RequireAdmin />}>
              <Route path="/admin" element={<AdminOverviewPage />} />
              <Route path="/admin/users" element={<AdminUsersPage />} />
              <Route
                path="/admin/communities"
                element={<AdminCommunitiesPage />}
              />
              <Route path="/admin/workers" element={<AdminWorkersPage />} />
              <Route path="/admin/versions" element={<AdminVersionsPage />} />
              <Route path="/admin/audit" element={<AdminAuditPage />} />
            </Route>
          </Route>

          <Route path="*" element={<NotFoundPage />} />
        </RoutesOrNotFound>
      </ToastProvider>
    </ErrorBoundary>
  );
}
