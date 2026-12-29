import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import { QueryStatus } from "../components/QueryStatus.tsx";
import { t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbiddenRead } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import {
  AuditFilterFields,
  type AuditFilters,
  AuditPaging,
  AuditTable,
  applyAuditParams,
  EMPTY_FILTERS,
  isUuid,
  PAGE_SIZE,
  type RowFilter,
} from "./auditShared.tsx";
import { useFilterParams, useOffsetParam } from "./urlState.ts";

// The filter keys kept in the URL query string.
const FILTER_KEYS = ["operation", "actor", "since", "until"] as const;

export function auditKey(
  communityId: string,
  filters: AuditFilters,
  offset: number,
) {
  return ["communities", communityId, "audit", filters, offset] as const;
}

// Build the audit-list URL. Blank filters are omitted. The result is cast back
// to the template path so the typed response stays AuditLogResponse.
function auditUrl(
  communityId: string,
  filters: AuditFilters,
  offset: number,
): "/api/communities/{community_id}/audit" {
  const base = apiPath("/api/communities/{community_id}/audit", {
    community_id: communityId,
  });
  const params = new URLSearchParams();
  applyAuditParams(params, filters);
  params.set("limit", String(PAGE_SIZE));
  params.set("offset", String(offset));
  return `${base}?${params.toString()}` as "/api/communities/{community_id}/audit";
}

// Audit tab (WEBUI_SPEC.md 6.10): filterable, paged view of the community audit
// trail. The API gates the list by `audit:read`; its 403 goes to onForbidden.
export function CommunityAuditTab({
  communityId,
  can,
}: {
  communityId: string;
  can: Can;
}) {
  if (!can("audit:read")) {
    return <p className="field-error">{t("permissions.denied")}</p>;
  }
  return <Loaded communityId={communityId} />;
}

function Loaded({ communityId }: { communityId: string }) {
  // Applied filters live in the URL query string so reloads and shared links
  // restore them; `draft` is the in-progress input.
  const [urlFilters, applyFilters] = useFilterParams(FILTER_KEYS);
  const filters: AuditFilters = { ...EMPTY_FILTERS, ...urlFilters };
  const [draft, setDraft] = useState<AuditFilters>(filters);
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
    queryKey: auditKey(communityId, filters, offset),
    queryFn: ({ signal }) =>
      api.get(auditUrl(communityId, filters, offset), { signal }),
    placeholderData: keepPreviousData,
  });
  const queryState = classifyQueryResult(query);

  useOnForbiddenRead(query);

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
    <section className="audit">
      <div className="page-head">
        <h2>{t("communitySettings.audit.heading")}</h2>
      </div>

      <div className="audit-filters">
        <AuditFilterFields
          draft={draft}
          actorError={actorError}
          onChange={(next) => {
            setActorError(false);
            setDraft(next);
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
        <AuditTable records={records} onFilter={filterBy} />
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
