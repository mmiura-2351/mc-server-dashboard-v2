import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { adminCommunitiesPickerKey } from "../api/adminQueryKeys.ts";
import { api } from "../api/client.ts";
import { PageTitle } from "../components/PageTitle.tsx";
import { QueryStatus } from "../components/QueryStatus.tsx";
import { t } from "../i18n/index.ts";
import { classifyQueryResult } from "../queryState.ts";
import {
  AuditFilterFields,
  type AuditFilters,
  AuditPaging,
  AuditTable,
  applyAuditParams,
  isUuid,
  PAGE_SIZE,
  type RowFilter,
} from "./auditShared.tsx";
import { useFilterParams, useOffsetParam } from "./urlState.ts";

// The global view adds a `community` filter (empty = all communities) to the
// shared ones.
interface AdminAuditFilters extends AuditFilters {
  community: string;
}

const EMPTY: AdminAuditFilters = {
  operation: "",
  actor: "",
  since: "",
  until: "",
  community: "",
};

// The filter keys kept in the URL query string.
const FILTER_KEYS = [
  "operation",
  "actor",
  "since",
  "until",
  "community",
] as const;

// The community picker requests one page of the most the API serves at once;
// the page says so when more communities exist.
const PICKER_PAGE_SIZE = 100;

// Build the global audit-list URL. Blank filters are omitted. The result is
// cast back to the path literal so the typed response stays AuditLogResponse.
function auditUrl(filters: AdminAuditFilters, offset: number): "/api/audit" {
  const params = new URLSearchParams();
  if (filters.community !== "") {
    params.set("community", filters.community);
  }
  applyAuditParams(params, filters);
  params.set("limit", String(PAGE_SIZE));
  params.set("offset", String(offset));
  return `/api/audit?${params.toString()}` as "/api/audit";
}

// Platform-admin global Audit page (WEBUI_SPEC.md 6.12): the community Audit
// tab's filters and paging, plus a community picker and a Community column.
// RequireAdmin (App.tsx) gates the route, and the API refuses `/audit` to
// anyone but a platform admin.
export function AdminAuditPage() {
  // The picker lists ALL communities, not just the admin's own.
  const communitiesQuery = useQuery({
    queryKey: adminCommunitiesPickerKey(PICKER_PAGE_SIZE),
    queryFn: ({ signal }) =>
      api.get(
        `/api/admin/communities?limit=${PICKER_PAGE_SIZE}&offset=0` as "/api/admin/communities",
        { signal },
      ),
  });
  const communities = communitiesQuery.data?.communities;
  // The picker holds one page, so say so when more communities exist.
  const communityTotal = communitiesQuery.data?.total ?? 0;
  const communitiesTruncated =
    communities !== undefined && communityTotal > communities.length;
  // Applied filters live in the URL query string so reloads and shared links
  // restore them; `draft` is the in-progress input.
  const [urlFilters, applyFilters] = useFilterParams(FILTER_KEYS);
  const filters: AdminAuditFilters = { ...EMPTY, ...urlFilters };
  const [draft, setDraft] = useState<AdminAuditFilters>(filters);
  // The community filtered by when the picker does not list it: a deleted one,
  // or one past its page. Without an option it would show "All communities".
  const unlistedCommunity =
    communitiesQuery.isPending ||
    communities?.some((c) => c.id === filters.community) === true
      ? ""
      : filters.community;
  // Page offset lives in `?offset=N` so Back restores the prior page.
  const [offset, setOffset] = useOffsetParam();
  const [actorError, setActorError] = useState(false);

  // Re-sync the draft when the URL changes, as on Back and forward. The
  // signature folds the filter values into one stable dep, so it does not fire
  // on every render's fresh object.
  const urlSignature = JSON.stringify(urlFilters);
  // biome-ignore lint/correctness/useExhaustiveDependencies: `urlSignature` stands in for the filter values; `filters` is derived from them.
  useEffect(() => {
    setDraft(filters);
  }, [urlSignature]);

  const query = useQuery({
    queryKey: ["admin", "audit", filters, offset],
    queryFn: ({ signal }) => api.get(auditUrl(filters, offset), { signal }),
    placeholderData: keepPreviousData,
  });
  const queryState = classifyQueryResult(query);

  const apply = () => {
    // The API's `actor` param is a UUID; refuse free text here rather than let
    // it 422 into the generic load error.
    if (draft.actor.trim() !== "" && !isUuid(draft.actor.trim())) {
      setActorError(true);
      return;
    }
    setActorError(false);
    // Writes the filters to the URL and drops the offset, in one history entry.
    applyFilters(draft);
  };

  // From the applied filters, not the draft: what is typed and not applied goes.
  const filterBy = (filter: RowFilter, value: string) => {
    const next = { ...filters, [filter]: value };
    setActorError(false);
    setDraft(next);
    applyFilters(next);
  };

  const records = query.data?.records ?? [];
  // limit/offset paging gives no total: a full page implies there may be more.
  const hasNext = records.length === PAGE_SIZE;

  return (
    <section className="admin-audit audit">
      <div className="page-head">
        <PageTitle page={t("page.adminAudit")} />
        <h1>{t("page.adminAudit")}</h1>
      </div>

      <div className="audit-filters">
        <label className="field">
          {t("admin.audit.filterCommunity")}
          <select
            value={draft.community}
            onChange={(e) =>
              setDraft((d) => ({ ...d, community: e.target.value }))
            }
          >
            <option value="">{t("admin.audit.filterCommunityAll")}</option>
            {unlistedCommunity !== "" && (
              <option value={unlistedCommunity}>
                {t("admin.audit.filterCommunityUnlisted", {
                  id: unlistedCommunity,
                })}
              </option>
            )}
            {(communities ?? []).map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
          {communitiesTruncated && communities !== undefined && (
            <div className="hint">
              {t("admin.audit.communitiesTruncated", {
                n: communities.length,
                total: communityTotal,
              })}
            </div>
          )}
        </label>
        <AuditFilterFields
          draft={draft}
          actorError={actorError}
          onChange={(next) => {
            setActorError(false);
            setDraft((d) => ({ ...next, community: d.community }));
          }}
        />
        <button type="button" className="btn primary" onClick={apply}>
          {t("communitySettings.audit.apply")}
        </button>
      </div>

      {/* Error only when there is nothing to show: a failed background refetch
          keeps `data`, so the cached list keeps rendering. */}
      {queryState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("communitySettings.audit.loadError")}
        </p>
      ) : (
        <QueryStatus
          of={JSON.stringify([filters, offset])}
          hidden={records.length > 0}
        >
          {/* The previous page stays while the next one loads. */}
          {queryState.kind === "pending" || query.isPlaceholderData
            ? t("communitySettings.audit.loading")
            : records.length === 0
              ? t("communitySettings.audit.empty")
              : t("communitySettings.audit.count", { count: records.length })}
        </QueryStatus>
      )}
      {records.length > 0 && (
        <AuditTable records={records} onFilter={filterBy} showCommunity />
      )}

      <AuditPaging
        offset={offset}
        hasNext={hasNext}
        isFetching={query.isFetching}
        onPrev={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
        onNext={() => setOffset(offset + PAGE_SIZE)}
      />
    </section>
  );
}
