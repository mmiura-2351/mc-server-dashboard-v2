import { useQuery } from "@tanstack/react-query";
import {
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link, useParams } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import { isComposing } from "../components/isComposing.ts";
import { MenuButton } from "../components/MenuButton.tsx";
import { Modal } from "../components/Modal.tsx";
import { MotdText } from "../components/MotdText.tsx";
import { CommunityPageTitle, PageTitle } from "../components/PageTitle.tsx";
import { Popover } from "../components/Popover.tsx";
import { ResizableTable } from "../components/ResizableColumns.tsx";
import { useServerToast } from "../components/useServerToast.ts";
import { shortId } from "../format.ts";
import { t } from "../i18n/index.ts";
import { motdOverride } from "../motd.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";
import { PermissionsNotLoaded } from "../permissions/PermissionsNotLoaded.tsx";
import { type Permissions, usePermissions } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { dashboardPath } from "../routes.ts";
import {
  isEulaNotAccepted,
  type LifecycleAction,
  lifecycleErrorMessage,
} from "./lifecycleErrors.ts";
import { stampedQueryFn } from "./restReads.ts";
import { ServerAddressBadges } from "./ServerAddressBadges.tsx";
import {
  actionApplies,
  bucketOf,
  converging,
  crashNotRestarted,
  finalSnapshotRefusal,
  heldNoticeKey,
  normalizeState,
  type ObservedState,
  STATE_BUCKETS,
  type StateBucket,
  startRefusal,
  statePill,
  statesForBucket,
} from "./serverState.ts";
import { useFilterParams } from "./urlState.ts";
import { serversKey, useCommunityEvents } from "./useCommunityEvents.ts";
import {
  transitionalState,
  useLifecycleMutation,
} from "./useLifecycleMutation.ts";

type ServerResponse = components["schemas"]["ServerResponse"];

// Dashboard server-list layout. Cards are the default; the table view is the
// compact alternative for many servers / narrow screens.
type ViewMode = "cards" | "table";
const VIEW_MODE_KEY = "mcsd.dashboard.viewMode";

// Persist the chosen view across reloads, mirroring the column-width persistence
// in ResizableColumns (best-effort localStorage, never break on corrupt/blocked
// storage; fall back to the card default).
function loadViewMode(): ViewMode {
  try {
    return localStorage.getItem(VIEW_MODE_KEY) === "table" ? "table" : "cards";
  } catch {
    return "cards";
  }
}

function saveViewMode(mode: ViewMode): void {
  try {
    localStorage.setItem(VIEW_MODE_KEY, mode);
  } catch {
    // Best-effort persistence; ignore quota/availability failures.
  }
}

function useViewMode(): [ViewMode, (mode: ViewMode) => void] {
  const [mode, setMode] = useState<ViewMode>(() => loadViewMode());
  const select = (next: ViewMode) => {
    setMode(next);
    saveViewMode(next);
  };
  return [mode, select];
}

// Sort preference, persisted in localStorage like the view mode.
type SortField = "name" | "state" | "type";
type SortDir = "asc" | "desc";
interface SortPref {
  field: SortField;
  dir: SortDir;
}
const SORT_KEY = "mcsd.dashboard.sort";
const DEFAULT_SORT: SortPref = { field: "name", dir: "asc" };

function loadSort(): SortPref {
  try {
    const raw = localStorage.getItem(SORT_KEY);
    if (raw === null) return DEFAULT_SORT;
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    const field = parsed.field;
    const dir = parsed.dir;
    if (
      (field === "name" || field === "state" || field === "type") &&
      (dir === "asc" || dir === "desc")
    ) {
      return { field, dir };
    }
  } catch {
    // Corrupt/blocked storage.
  }
  return DEFAULT_SORT;
}

function saveSort(pref: SortPref): void {
  try {
    localStorage.setItem(SORT_KEY, JSON.stringify(pref));
  } catch {
    // Best-effort.
  }
}

function useSortPref(): [SortPref, (next: SortPref) => void] {
  const [pref, setPref] = useState<SortPref>(() => loadSort());
  const update = (next: SortPref) => {
    setPref(next);
    saveSort(next);
  };
  return [pref, update];
}

// Toggle sort: clicking the same field flips direction; a new field resets to asc.
function toggleSort(current: SortPref, field: SortField): SortPref {
  if (current.field === field) {
    return { field, dir: current.dir === "asc" ? "desc" : "asc" };
  }
  return { field, dir: "asc" };
}

// URL-driven filter keys for the dashboard.
const FILTER_KEYS = ["search", "state"] as const;

// Parse the `state` URL param into the selected buckets, keeping only tokens
// that are bucket keys (STATE_BUCKETS is the single source). A bookmark
// carrying another token, such as a raw state name (`state=starting`), thus
// selects nothing rather than counting a phantom bucket over an empty list.
// Canonical bucket order is preserved.
function parseStateBuckets(stateFilter: string): StateBucket[] {
  const tokens = stateFilter ? stateFilter.split(",").filter(Boolean) : [];
  return STATE_BUCKETS.filter((bucket) => tokens.includes(bucket));
}

// Apply client-side filtering to the server list. The `state` param holds a
// comma-separated set of bucket keys; a server matches when the bucket of its
// observed state is selected. An empty set shows all servers.
function filterServers(
  servers: ServerResponse[],
  search: string,
  stateFilter: string,
): ServerResponse[] {
  const needle = search.trim().toLowerCase();
  const buckets = new Set(parseStateBuckets(stateFilter));
  return servers.filter((s) => {
    if (needle && !s.name.toLowerCase().includes(needle)) return false;
    if (
      buckets.size > 0 &&
      !buckets.has(bucketOf(normalizeState(s.observed_state)))
    )
      return false;
    return true;
  });
}

// Apply client-side sorting to the server list.
function sortServers(
  servers: ServerResponse[],
  pref: SortPref,
): ServerResponse[] {
  const sorted = [...servers];
  sorted.sort((a, b) => {
    let cmp: number;
    switch (pref.field) {
      case "name":
        cmp = a.name.localeCompare(b.name);
        break;
      case "state":
        cmp = normalizeState(a.observed_state).localeCompare(
          normalizeState(b.observed_state),
        );
        break;
      case "type":
        cmp = a.server_type.localeCompare(b.server_type);
        break;
    }
    // Secondary sort by name (case-insensitive) for deterministic ordering
    // when the primary field values are equal.
    if (cmp === 0 && pref.field !== "name") {
      cmp = a.name.localeCompare(b.name);
    }
    return pref.dir === "desc" ? -cmp : cmp;
  });
  return sorted;
}

export function DashboardPage() {
  // The community to list is the URL `:cid` — not the active community, which
  // can disagree with the URL on a stale bookmark or a community the user has
  // left. The active-community list (the caller's membership) is only used to
  // confirm the URL cid is one the caller belongs to.
  const { cid } = useParams();
  const { communities } = useActiveCommunity();

  // Membership still loading: hold the chrome rather than flash a not-found.
  if (communities === undefined) {
    return (
      <DashboardChrome>
        <PageTitle page={t("page.dashboard")} />
        <p className="sub">{t("dashboard.loading")}</p>
      </DashboardChrome>
    );
  }
  // The URL names a community the caller is not a member of (or no cid at all):
  // show a clear not-found state instead of silently listing another community.
  if (cid === undefined || !communities.some((c) => c.id === cid)) {
    return (
      <DashboardChrome>
        <PageTitle page={t("community.notFound.title")} />
        <div className="empty">
          <div className="big">{t("community.notFound.title")}</div>
          <p className="sub">{t("community.notFound.body")}</p>
        </div>
      </DashboardChrome>
    );
  }
  // Keyed by the community, so a question about a start in one is not asked over
  // another.
  return (
    <>
      <CommunityPageTitle communityId={cid} page={t("page.dashboard")} />
      <Loaded key={cid} communityId={cid} />
    </>
  );
}

function DashboardChrome({
  children,
  degraded = false,
  toolbar,
}: {
  children: ReactNode;
  degraded?: boolean;
  toolbar?: ReactNode;
}) {
  return (
    <>
      <div className="page-head">
        <div>
          <h1>{t("page.dashboard")}</h1>
          <div className="sub">{t("dashboard.subtitle")}</div>
        </div>
        {degraded && (
          <span className="pill live-degraded" role="status">
            {t("dashboard.liveDegraded")}
          </span>
        )}
        {toolbar && <div className="actions">{toolbar}</div>}
      </div>
      {children}
    </>
  );
}

// Card/table view switch, persisted in localStorage. A segmented control with
// `aria-pressed` so assistive tech reports the active view.
function ViewToggle({
  view,
  onSelect,
}: {
  view: ViewMode;
  onSelect: (view: ViewMode) => void;
}) {
  return (
    <fieldset className="view-toggle" aria-label={t("dashboard.view.label")}>
      <button
        type="button"
        className="btn sm"
        aria-pressed={view === "cards"}
        onClick={() => onSelect("cards")}
      >
        {t("dashboard.view.cards")}
      </button>
      <button
        type="button"
        className="btn sm"
        aria-pressed={view === "table"}
        onClick={() => onSelect("table")}
      >
        {t("dashboard.view.table")}
      </button>
    </fieldset>
  );
}

function Loaded({ communityId }: { communityId: string }) {
  const permissions = usePermissions();
  const degraded = useCommunityEvents(communityId);
  const [view, setView] = useViewMode();
  const [sort, setSort] = useSortPref();
  const [filters, setFilters] = useFilterParams(FILTER_KEYS);
  // The starts refused for the EULA, each as the start that accepts it; the
  // dialog asks for the first. Held here and not in the row: a start in flight
  // can take its row out of the filter, and the refusal then mounts a new one.
  const [eulaStarts, setEulaStarts] = useState<EulaStart[]>([]);
  const askEula = (start: EulaStart) =>
    setEulaStarts((starts) => [...starts, start]);
  const closeEula = () => setEulaStarts((starts) => starts.slice(1));

  // The search input uses a local draft so each keystroke does not push a
  // history entry. Filtering applies the draft immediately for instant
  // feedback; the URL is updated on blur / Enter.
  const [searchDraft, setSearchDraft] = useState(filters.search);
  useEffect(() => {
    setSearchDraft(filters.search);
  }, [filters.search]);

  const commitSearch = useCallback(() => {
    if (searchDraft !== filters.search) {
      setFilters({ ...filters, search: searchDraft });
    }
  }, [searchDraft, filters, setFilters]);

  const query = useQuery({
    queryKey: serversKey(communityId),
    // Stamped so live status frames are ordered against each REST attempt.
    queryFn: stampedQueryFn(({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers", {
          community_id: communityId,
        }),
        { signal },
      ),
    ),
  });
  const resultState = classifyQueryResult(query);

  // Hooks must be called unconditionally (Rules of Hooks), so filter/sort are
  // computed before the early-return branches. They operate on an empty array
  // when the query has not resolved yet.
  const servers = resultState.kind === "data" ? resultState.data : [];
  const filtered = useMemo(
    () => filterServers(servers, searchDraft, filters.state),
    [servers, searchDraft, filters.state],
  );
  const sorted = useMemo(() => sortServers(filtered, sort), [filtered, sort]);

  // The question goes with its server, whether deleted or no longer readable.
  const askable = eulaStarts.filter((start) =>
    servers.some((s) => s.id === start.serverId),
  );
  if (askable.length < eulaStarts.length) {
    setEulaStarts(askable);
  }

  if (resultState.kind === "pending") {
    return (
      <DashboardChrome>
        <p className="sub">{t("dashboard.loading")}</p>
      </DashboardChrome>
    );
  }
  // The API lists the servers only for a member with `server:read`. A refresh
  // does not help one without it.
  if (query.error instanceof ApiError && query.error.status === 403) {
    return (
      <DashboardChrome>
        <p className="sub">{t("dashboard.noRead")}</p>
      </DashboardChrome>
    );
  }
  // Full-page error only when there is nothing to show (the initial load
  // failed). A failed background refetch retains `data`, so the cached list
  // keeps rendering through transient API blips; the WS-driven degraded pill
  // already signals that live updates are down.
  if (resultState.kind === "error") {
    return (
      <DashboardChrome>
        <p className="field-error">{t("dashboard.loadError")}</p>
      </DashboardChrome>
    );
  }

  if (servers.length === 0) {
    return (
      <DashboardChrome degraded={degraded}>
        <EmptyState communityId={communityId} permissions={permissions} />
      </DashboardChrome>
    );
  }

  return (
    <DashboardChrome
      degraded={degraded}
      toolbar={<ViewToggle view={view} onSelect={setView} />}
    >
      <DashboardFilterBar
        filters={filters}
        searchDraft={searchDraft}
        onSearchDraftChange={setSearchDraft}
        onSearchCommit={commitSearch}
        onFiltersChange={setFilters}
        sort={sort}
        onSortChange={setSort}
        view={view}
      />
      {sorted.length === 0 ? (
        <div className="empty">
          <p className="sub">{t("dashboard.filter.noMatch")}</p>
        </div>
      ) : view === "table" ? (
        <ServerTable
          servers={sorted}
          communityId={communityId}
          permissions={permissions}
          sort={sort}
          onSort={setSort}
          askEula={askEula}
        />
      ) : (
        <div className="grid cols-2">
          {sorted.map((server) => (
            <ServerCard
              key={server.id}
              server={server}
              communityId={communityId}
              permissions={permissions}
              askEula={askEula}
            />
          ))}
        </div>
      )}
      <EulaModal
        open={eulaStarts.length > 0}
        onClose={closeEula}
        onAccept={() => {
          eulaStarts[0].acceptAndStart();
          closeEula();
        }}
      />
    </DashboardChrome>
  );
}

// The create button and its hint are for a member with `server:create` only.
// Until the permission set is loaded, its loading line or load error stands in
// their place: a set not known yet says nothing about who may create.
function EmptyState({
  communityId,
  permissions,
}: {
  communityId: string;
  permissions: Permissions;
}) {
  if (permissions.status !== "loaded") {
    return (
      <div className="empty">
        <div className="big">{t("dashboard.empty")}</div>
        <PermissionsNotLoaded
          permissions={permissions}
          loading={t("auth.loading")}
        />
      </div>
    );
  }
  if (!permissions.can("server:create")) {
    return (
      <div className="empty">
        <div className="big">{t("dashboard.empty")}</div>
        <p className="sub">{t("dashboard.emptyHintNoCreate")}</p>
      </div>
    );
  }
  return (
    <div className="empty">
      <div className="big">{t("dashboard.empty")}</div>
      <p className="sub">{t("dashboard.emptyHint")}</p>
      <Link
        className="btn primary"
        to={`${dashboardPath(communityId)}/servers/new`}
      >
        {t("dashboard.createServer")}
      </Link>
    </div>
  );
}

// Filter and sort controls rendered above both card and table views. The search
// input uses a local draft (owned by Loaded) to avoid pushing a browser history
// entry per keystroke; the draft syncs to the URL on blur or Enter (the audit
// pages use a separate "Apply" button for the same reason).
function DashboardFilterBar({
  filters,
  searchDraft,
  onSearchDraftChange,
  onSearchCommit,
  onFiltersChange,
  sort,
  onSortChange,
  view,
}: {
  filters: Record<"search" | "state", string>;
  searchDraft: string;
  onSearchDraftChange: (value: string) => void;
  onSearchCommit: () => void;
  onFiltersChange: (next: Record<"search" | "state", string>) => void;
  sort: SortPref;
  onSortChange: (next: SortPref) => void;
  view: ViewMode;
}) {
  const activeBuckets = useMemo(
    () => new Set<StateBucket>(parseStateBuckets(filters.state)),
    [filters.state],
  );

  const toggleBucket = (bucket: StateBucket) => {
    const next = new Set(activeBuckets);
    if (next.has(bucket)) {
      next.delete(bucket);
    } else {
      next.add(bucket);
    }
    // Serialise in the canonical bucket order so the URL param is stable.
    onFiltersChange({
      ...filters,
      state: STATE_BUCKETS.filter((b) => next.has(b)).join(","),
    });
  };

  const clearBuckets = () => onFiltersChange({ ...filters, state: "" });

  return (
    <div className="dashboard-filters">
      <input
        type="text"
        className="filter-search"
        placeholder={t("dashboard.filter.search")}
        value={searchDraft}
        onChange={(e) => onSearchDraftChange(e.target.value)}
        onBlur={onSearchCommit}
        onKeyDown={(e) => {
          // An Enter that confirms an IME conversion is the IME's.
          if (e.key === "Enter" && !isComposing(e.nativeEvent)) {
            onSearchCommit();
          }
        }}
        aria-label={t("dashboard.filter.search")}
      />
      <Popover
        buttonAriaLabel={
          activeBuckets.size > 0
            ? t("dashboard.filter.stateCount", { count: activeBuckets.size })
            : t("dashboard.filter.state")
        }
        buttonClassName="btn sm filter-state-trigger"
        panelClassName="filter-state-menu"
        label={
          <>
            {t("dashboard.filter.stateLabel")}
            <span aria-hidden="true"> ▾</span>
            {/* Badge = number of selected buckets; hidden when zero. */}
            {activeBuckets.size > 0 && (
              <span className="badge count" aria-hidden="true">
                {activeBuckets.size}
              </span>
            )}
          </>
        }
      >
        <fieldset
          className="filter-state-buckets"
          aria-label={t("dashboard.filter.state")}
        >
          {STATE_BUCKETS.map((bucket) => {
            // Reuse a representative state's pill color as the row affordance;
            // statesForBucket keeps the 4→raw mapping the single source.
            const pill = statePill(statesForBucket(bucket)[0]);
            return (
              <label key={bucket} className="filter-state-option">
                <input
                  type="checkbox"
                  checked={activeBuckets.has(bucket)}
                  onChange={() => toggleBucket(bucket)}
                />
                <span className={`pill ${pill.className}`}>
                  {t(`dashboard.filter.bucket.${bucket}`)}
                </span>
              </label>
            );
          })}
          <ActionButton
            type="button"
            className="btn sm ghost filter-state-clear"
            disabled={activeBuckets.size === 0}
            onClick={clearBuckets}
          >
            {t("dashboard.filter.clear")}
          </ActionButton>
        </fieldset>
      </Popover>
      {/* In card view, show an explicit sort control; table view uses column headers. */}
      {view === "cards" && (
        <SortControl sort={sort} onSortChange={onSortChange} />
      )}
    </div>
  );
}

const SORT_FIELDS: {
  field: SortField;
  labelKey:
    | "dashboard.sort.name"
    | "dashboard.sort.state"
    | "dashboard.sort.type";
}[] = [
  { field: "name", labelKey: "dashboard.sort.name" },
  { field: "state", labelKey: "dashboard.sort.state" },
  { field: "type", labelKey: "dashboard.sort.type" },
];

function SortControl({
  sort,
  onSortChange,
}: {
  sort: SortPref;
  onSortChange: (next: SortPref) => void;
}) {
  return (
    <fieldset className="sort-control" aria-label={t("dashboard.sort.label")}>
      <span className="sort-label">{t("dashboard.sort.label")}:</span>
      {SORT_FIELDS.map(({ field, labelKey }) => (
        <button
          key={field}
          type="button"
          className="btn sm"
          aria-pressed={sort.field === field}
          onClick={() => onSortChange(toggleSort(sort, field))}
        >
          {t(labelKey)}
          {sort.field === field && (sort.dir === "asc" ? " ▲" : " ▼")}
        </button>
      ))}
    </fieldset>
  );
}

// A sortable table column header that keeps the label text intact (for
// getByText-style test queries) and renders the direction indicator in a
// separate aria-hidden span.
function SortableHeader({
  field,
  sort,
  onSort,
  children,
}: {
  field: SortField;
  sort: SortPref;
  onSort: (next: SortPref) => void;
  children: ReactNode;
}) {
  const active = sort.field === field;
  const handleSort = () => onSort(toggleSort(sort, field));
  return (
    <th
      className="sortable"
      aria-sort={
        active ? (sort.dir === "asc" ? "ascending" : "descending") : "none"
      }
      tabIndex={0}
      onClick={handleSort}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          handleSort();
        }
      }}
    >
      {children}
      {active && (
        <span aria-hidden="true">{sort.dir === "asc" ? " ▲" : " ▼"}</span>
      )}
    </th>
  );
}

// Opens the EULA dialog, whose accept button runs the given start.
type AskEula = (start: EulaStart) => void;

interface EulaStart {
  serverId: string;
  acceptAndStart: () => void;
}

// The per-server lifecycle mutation plus the observed/optimistic state, shared
// by the card and table rows so neither duplicates the start/stop/restart
// business logic. The optimistic list-cache patch, its rollback and the settle
// refetch live in useLifecycleMutation, shared with the detail page. Several
// rows can fail at once, so each toast names its server.
function useLifecycle(
  server: ServerResponse,
  communityId: string,
  askEula: AskEula,
) {
  const showServerToast = useServerToast();
  const onForbidden = useOnForbidden();

  const mutation = useLifecycleMutation({
    communityId,
    serverId: server.id,
    cacheKey: serversKey(communityId),
    invalidateKeys: [serversKey(communityId)],
    onError: (error, action) => {
      // 403 → the permission glue (toast + capability refetch). Everything else
      // → the shared lifecycle mapping: known non-race 409 reasons get a
      // specific toast, other 409s the "state changed — refresh" treatment
      // (WEBUI_SPEC.md 7.4; the refetch already runs on settle), recognized 503
      // reasons their own message, a request no answer came back for one that
      // says it may still be running, the rest a generic toast. The verb goes
      // with it on both the 409 and the 503 path: for a few reasons what the
      // failure left pending, or left unconfirmed, depends on it, and so does
      // the refusal a stop's Worker holds the server for.
      if (onForbidden(error, { server })) {
        return;
      }
      if (isEulaNotAccepted(error)) {
        askEula({
          serverId: server.id,
          acceptAndStart: () =>
            mutation.mutate({ action: "start", query: "accept_eula=true" }),
        });
        return;
      }
      showServerToast(
        server,
        t(
          lifecycleErrorMessage(
            error,
            action,
            finalSnapshotRefusal(server.final_snapshot_refusal),
          ),
        ),
        "error",
      );
    },
  });

  const state = normalizeState(server.observed_state);
  // While a request is in flight, show the transition it requests so the pill
  // moves immediately, before the list refetch returns.
  const displayState: ObservedState = mutation.isPending
    ? transitionalState(mutation.variables.action)
    : state;

  return { mutation, state, displayState };
}

// The state pill for an observed/optimistic state.
function StatePill({ state }: { state: ObservedState }) {
  const pill = statePill(state);
  return (
    <span className={`pill ${pill.className}${pill.blink ? " blink" : ""}`}>
      {t(pill.labelKey)}
    </span>
  );
}

// The desired/observed drift affordance for a list row, by the detail page
// header's rule and string (`converging` and `crashNotRestarted` in
// serverState.ts): until the server converges on the intent, show an
// "applying…" hint, except for a crash the reconciler leaves alone, which
// nothing converges until the operator acts. Without it a pending intent is
// invisible on the list — e.g. a stop whose dispatch failed leaves
// desired=stopped while the process keeps running, yet the row would otherwise
// show only a green pill. The mark rides on the row wherever the observed
// state's bucket passes the filter; it does not change which rows
// `filterServers` keeps.
function DriftPill({ server }: { server: ServerResponse }) {
  const state = normalizeState(server.observed_state);
  if (
    crashNotRestarted(
      state,
      server.desired_state,
      server.crash_not_restarted,
    ) ||
    !converging(state, server.desired_state, server.assigned_worker_id !== null)
  ) {
    return null;
  }
  return (
    <span className="pill settling blink" role="status">
      {t("serverDetail.converging")}
    </span>
  );
}

interface ServerRowProps {
  server: ServerResponse;
  communityId: string;
  permissions: Permissions;
  askEula: AskEula;
}

function ServerCard({
  server,
  communityId,
  permissions,
  askEula,
}: ServerRowProps) {
  const { mutation, state, displayState } = useLifecycle(
    server,
    communityId,
    askEula,
  );
  // The server's MOTD, formatted, under its name.
  const motd = motdOverride(server.config);
  const nameRef = useRef<HTMLAnchorElement>(null);

  return (
    <div className="card server-card">
      <div className="head">
        <span className="name">
          <Link
            ref={nameRef}
            to={`${dashboardPath(communityId)}/servers/${server.id}`}
          >
            {server.name}
          </Link>
        </span>
        <StatePill state={displayState} />
        <DriftPill server={server} />
      </div>
      {motd !== "" && (
        <div className="motd">
          <MotdText text={motd} />
        </div>
      )}
      <div className="meta">
        <span className="badge type">
          {server.server_type} {server.mc_version}
        </span>
        <ServerAddressBadges
          server={server}
          buttonClassName="badge copyable"
          fallback={
            server.game_port !== null && (
              <span className="badge">:{server.game_port}</span>
            )
          }
        />
      </div>
      <div className="foot">
        <ServerActions
          server={server}
          state={state}
          pending={mutation.isPending ? mutation.variables.action : null}
          permissions={permissions}
          onRun={(action) => mutation.mutate({ action })}
          nameRef={nameRef}
        />
        <span className="right" title={server.assigned_worker_id ?? undefined}>
          {server.assigned_worker_id !== null
            ? `${t("dashboard.col.worker")}: ${shortId(server.assigned_worker_id)}`
            : t("dashboard.noWorker")}
        </span>
      </div>
    </div>
  );
}

// Compact table view: the same servers/data as the cards, reusing the
// ResizableTable column affordances and the shared serverState helpers.
function ServerTable({
  servers,
  communityId,
  permissions,
  sort,
  onSort,
  askEula,
}: {
  servers: ServerResponse[];
  communityId: string;
  permissions: Permissions;
  sort: SortPref;
  onSort: (next: SortPref) => void;
  askEula: AskEula;
}) {
  return (
    <div className="card dashboard-table" style={{ padding: 0 }}>
      <ResizableTable storageKey="mcsd.colw.dashboard-servers" className="data">
        <thead>
          <tr>
            <SortableHeader field="name" sort={sort} onSort={onSort}>
              {t("dashboard.col.name")}
            </SortableHeader>
            <SortableHeader field="state" sort={sort} onSort={onSort}>
              {t("dashboard.col.state")}
            </SortableHeader>
            <SortableHeader field="type" sort={sort} onSort={onSort}>
              {t("dashboard.col.type")}
            </SortableHeader>
            <th>{t("dashboard.col.address")}</th>
            <th>{t("dashboard.col.worker")}</th>
            <th className="actions">{t("dashboard.col.actions")}</th>
          </tr>
        </thead>
        <tbody>
          {servers.map((server) => (
            <ServerRow
              key={server.id}
              server={server}
              communityId={communityId}
              permissions={permissions}
              askEula={askEula}
            />
          ))}
        </tbody>
      </ResizableTable>
    </div>
  );
}

function ServerRow({
  server,
  communityId,
  permissions,
  askEula,
}: ServerRowProps) {
  const { mutation, state, displayState } = useLifecycle(
    server,
    communityId,
    askEula,
  );
  const nameRef = useRef<HTMLAnchorElement>(null);

  return (
    <tr>
      <td>
        <Link
          ref={nameRef}
          to={`${dashboardPath(communityId)}/servers/${server.id}`}
        >
          {server.name}
        </Link>
      </td>
      <td>
        <StatePill state={displayState} />
        <DriftPill server={server} />
      </td>
      <td>
        {server.server_type} {server.mc_version}
      </td>
      <td>
        <ServerAddressBadges
          server={server}
          buttonClassName="copyable"
          buttonStyle={{
            cursor: "pointer",
            background: "none",
            border: "none",
            padding: 0,
            font: "inherit",
            color: "inherit",
          }}
          fallback={server.game_port ?? "—"}
        />
      </td>
      <td className="dim" title={server.assigned_worker_id ?? undefined}>
        {server.assigned_worker_id !== null
          ? shortId(server.assigned_worker_id)
          : t("dashboard.noWorker")}
      </td>
      <td>
        <ServerActions
          server={server}
          state={state}
          pending={mutation.isPending ? mutation.variables.action : null}
          permissions={permissions}
          onRun={(action) => mutation.mutate({ action })}
          nameRef={nameRef}
        />
      </td>
    </tr>
  );
}

function EulaModal({
  open,
  onClose,
  onAccept,
}: {
  open: boolean;
  onClose: () => void;
  onAccept: () => void;
}) {
  return (
    <Modal
      open={open}
      title={t("serverDetail.eulaDialog.title")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button type="button" className="btn primary" onClick={onAccept}>
            {t("serverDetail.eulaDialog.accept")}
          </button>
        </>
      }
    >
      <p>
        {t("serverDetail.eulaDialog.body")}{" "}
        <a
          href="https://aka.ms/MinecraftEULA"
          target="_blank"
          rel="noopener noreferrer"
        >
          {t("serverDetail.eulaDialog.link")}
        </a>
      </p>
    </Modal>
  );
}

// A lifecycle action a server's row offers. `reason` says why the API would
// refuse it, and the action then shows disabled with that reason. Only Start
// has one.
interface Offered {
  action: LifecycleAction;
  reason: string | null;
}

// The lifecycle actions the server page's header shows for this server
// (WEBUI_SPEC.md 6.4), in the order Start, Stop, Restart, among those the caller
// may use (controls render from a loaded permission set, WEBUI_SPEC.md 7.3: none
// before it loads). Start follows the API's start guard, whatever the server
// reads, and a Start held by the Worker a stop still holds says so, naming the
// Worker's refusal of the final snapshot when it holds the server for one. So
// does a Start held by a creation that has not finished.
function offeredActions(
  server: ServerResponse,
  state: ObservedState,
  permissions: Permissions,
): Offered[] {
  if (permissions.status !== "loaded") {
    return [];
  }
  const { can } = permissions;
  const desired = normalizeState(server.desired_state);
  const assigned = server.assigned_worker_id !== null;
  const offered: Offered[] = [];
  if (can("server:start", { serverId: server.id })) {
    const refusal = startRefusal(desired, assigned, server.creation_incomplete);
    const snapshotRefusal = finalSnapshotRefusal(server.final_snapshot_refusal);
    if (refusal !== "invalid_transition") {
      offered.push({
        action: "start",
        reason:
          refusal === "creation_incomplete"
            ? `${t("serverDetail.creationIncomplete.body.lead")}\n${t("serverDetail.creationIncomplete.body.action")}`
            : refusal === "transition_conflict"
              ? t(
                  snapshotRefusal === null
                    ? "serverDetail.startAwaitsRelease"
                    : heldNoticeKey(snapshotRefusal),
                )
              : null,
      });
    }
  }
  for (const action of ["stop", "restart"] as const) {
    if (
      can(`server:${action}`, { serverId: server.id }) &&
      actionApplies(action, state, desired, assigned)
    ) {
      offered.push({ action, reason: null });
    }
  }
  return offered;
}

// An action's visible label, and its accessible name, which also names the
// server so that a list of rows can be told apart.
function actionText(
  action: LifecycleAction,
  state: ObservedState,
  serverName: string,
): { label: string; name: string } {
  const key =
    action === "start" && state === "crashed" ? "startCrashed" : action;
  return {
    label: t(`dashboard.${key}`),
    name: t(`dashboard.${key}Server`, { name: serverName }),
  };
}

// Within this long of the row's last action, from its button or its menu, an
// activation of the button is dropped. A double click or a second Enter can
// land before the first one's request shows as pending, which would send it
// twice, or once the start has landed and the button reads Stop. A menu item
// hands the focus to the button when the menu button goes, so a second Enter
// there would stop the server just restarted. 500 ms is Windows' default
// double-click time.
const REPEAT_MS = 500;

// A server's lifecycle controls (WEBUI_SPEC.md 6.2): the first action it offers
// as a labelled button, and the rest in a menu. With nothing left for the menu
// there is no menu button, and with no action at all, nothing. `pending` is the
// action of the row's request in flight, and `nameRef` the server's name, which
// takes the focus when the controls that had it go.
function ServerActions({
  server,
  state,
  pending,
  permissions,
  onRun,
  nameRef,
}: {
  server: ServerResponse;
  state: ObservedState;
  pending: LifecycleAction | null;
  permissions: Permissions;
  onRun: (action: LifecycleAction) => void;
  nameRef: RefObject<HTMLAnchorElement | null>;
}) {
  const offered = offeredActions(server, state, permissions);
  // A request in flight can leave nothing that applies, as a start whose new
  // intent arrives before the server is placed. Its action stays, held, so the
  // button and its focus stay until the request settles.
  if (offered.length === 0 && pending !== null) {
    offered.push({ action: pending, reason: null });
  }
  const hasMenu = offered.length > 1;
  const empty = offered.length === 0;
  const buttonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLButtonElement>(null);
  const lastRun = useRef(Number.NEGATIVE_INFINITY);
  // Which of the controls has the focus: the button, or the menu (its button
  // or its items).
  const focusedOn = useRef<"button" | "menu" | null>(null);
  const reasonId = useId();

  // The browser leaves the focus on the page body when the control that has it
  // goes. When the menu button goes, as when its Restart puts the server in a
  // state nothing else applies to, the focus moves to the row's button; when
  // the button goes too, as for a user who may only stop a server they just
  // stopped, to the server's name.
  useLayoutEffect(() => {
    if (focusedOn.current === "menu" && !hasMenu) {
      focusedOn.current = null;
      (buttonRef.current ?? nameRef.current)?.focus();
    } else if (focusedOn.current === "button" && empty) {
      focusedOn.current = null;
      nameRef.current?.focus();
    }
  }, [hasMenu, empty, nameRef]);

  if (empty) {
    return null;
  }
  const [first, ...rest] = offered;
  const text = actionText(first.action, state, server.name);
  const unavailable = pending !== null || first.reason !== null;
  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: the focus here is only tracked, to move it when the control that has it goes; the buttons are the controls.
    <div
      className="server-actions"
      onFocus={(event) => {
        focusedOn.current = buttonRef.current?.contains(event.target)
          ? "button"
          : "menu";
      }}
      onBlur={(event) => {
        // A window that loses the focus leaves the control the active element.
        if (
          !event.currentTarget.contains(event.relatedTarget) &&
          document.activeElement !== event.target
        ) {
          focusedOn.current = null;
        }
      }}
    >
      {/* One element whatever its action, so a Start that turns into Stop keeps
          the focus. Never natively disabled: a disabled one still takes the
          focus, which gives a keyboard its reason and gives the focus somewhere
          to go when the menu button goes. */}
      <button
        ref={buttonRef}
        type="button"
        className={`btn sm${first.action === "start" ? " success" : ""}`}
        aria-disabled={unavailable || undefined}
        aria-label={text.name}
        aria-describedby={first.reason === null ? undefined : reasonId}
        title={first.reason ?? undefined}
        onClick={() => {
          const now = Date.now();
          if (unavailable || now - lastRun.current < REPEAT_MS) {
            return;
          }
          lastRun.current = now;
          onRun(first.action);
        }}
      >
        {text.label}
      </button>
      {first.reason !== null && (
        <span id={reasonId} className="visually-hidden">
          {first.reason}
        </span>
      )}
      {hasMenu && (
        <MenuButton
          triggerRef={menuRef}
          label="⋯"
          ariaLabel={t("dashboard.moreActions", { name: server.name })}
          className="btn sm"
          disabled={pending !== null}
          items={rest.map(({ action }) => {
            const item = actionText(action, state, server.name);
            return {
              label: item.label,
              ariaLabel: item.name,
              onSelect: () => {
                lastRun.current = Date.now();
                onRun(action);
              },
            };
          })}
        />
      )}
    </div>
  );
}
