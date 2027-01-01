/**
 * Shared audit pieces used by both the community-scoped Audit tab
 * (CommunityAuditTab, WEBUI_SPEC.md 6.10) and the platform-admin global Audit
 * page (AdminAuditPage, WEBUI_SPEC.md 6.12). Both render the same filter
 * inputs, map them to the same query params (operation/actor/since/until), and
 * render the same row shape; the global view adds a `community` filter and a
 * Community column on top.
 */

import { useId, useState } from "react";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { ResizableTable } from "../components/ResizableColumns.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";

type AuditRecordResponse = components["schemas"]["AuditRecordResponse"];

// The audit `operation` codes the backend records (the `<resource>:<action>`
// constants in api audit/domain/operations.py), mapped to their label keys. An
// explicit map, so a code the backend adds ahead of this dictionary is a plain
// `undefined` lookup that {@link operationLabel} falls back from.
const OPERATION_LABEL_KEY: Record<string, TranslationKey> = {
  "auth:login": "communitySettings.audit.op.auth:login",
  "auth:logout": "communitySettings.audit.op.auth:logout",
  "auth:register": "communitySettings.audit.op.auth:register",
  "auth:refresh": "communitySettings.audit.op.auth:refresh",
  "auth:refresh_reuse": "communitySettings.audit.op.auth:refresh_reuse",
  "auth:session_restore": "communitySettings.audit.op.auth:session_restore",
  "auth:password_change": "communitySettings.audit.op.auth:password_change",
  "auth:profile_update": "communitySettings.audit.op.auth:profile_update",
  "auth:account_delete": "communitySettings.audit.op.auth:account_delete",
  "auth:session_revoke": "communitySettings.audit.op.auth:session_revoke",
  "user:create": "communitySettings.audit.op.user:create",
  "user:deactivate": "communitySettings.audit.op.user:deactivate",
  "user:reactivate": "communitySettings.audit.op.user:reactivate",
  "user:delete": "communitySettings.audit.op.user:delete",
  "user:platform_admin_grant":
    "communitySettings.audit.op.user:platform_admin_grant",
  "user:platform_admin_revoke":
    "communitySettings.audit.op.user:platform_admin_revoke",
  "community:provision": "communitySettings.audit.op.community:provision",
  "community:update": "communitySettings.audit.op.community:update",
  "community:delete": "communitySettings.audit.op.community:delete",
  "member:add": "communitySettings.audit.op.member:add",
  "member:remove": "communitySettings.audit.op.member:remove",
  "role:assign": "communitySettings.audit.op.role:assign",
  "role:unassign": "communitySettings.audit.op.role:unassign",
  "role:create": "communitySettings.audit.op.role:create",
  "role:update": "communitySettings.audit.op.role:update",
  "role:delete": "communitySettings.audit.op.role:delete",
  "grant:create": "communitySettings.audit.op.grant:create",
  "grant:revoke": "communitySettings.audit.op.grant:revoke",
  "server:create": "communitySettings.audit.op.server:create",
  "server:update": "communitySettings.audit.op.server:update",
  "server:delete": "communitySettings.audit.op.server:delete",
  "server:start": "communitySettings.audit.op.server:start",
  "server:stop": "communitySettings.audit.op.server:stop",
  "server:restart": "communitySettings.audit.op.server:restart",
  "server:command": "communitySettings.audit.op.server:command",
  "server:release_without_snapshot":
    "communitySettings.audit.op.server:release_without_snapshot",
  "server:adopt_instance": "communitySettings.audit.op.server:adopt_instance",
  "server:admin_stop": "communitySettings.audit.op.server:admin_stop",
  "server:admin_delete": "communitySettings.audit.op.server:admin_delete",
  "server:set_worker": "communitySettings.audit.op.server:set_worker",
  "server:admin_clear_torn_working_set":
    "communitySettings.audit.op.server:admin_clear_torn_working_set",
  "server:export": "communitySettings.audit.op.server:export",
  "server:import": "communitySettings.audit.op.server:import",
  "backup:create": "communitySettings.audit.op.backup:create",
  "backup:restore": "communitySettings.audit.op.backup:restore",
  "backup:delete": "communitySettings.audit.op.backup:delete",
  "backup:upload": "communitySettings.audit.op.backup:upload",
  "backup:download": "communitySettings.audit.op.backup:download",
  "backup:force_restore": "communitySettings.audit.op.backup:force_restore",
  "backup:set_retention": "communitySettings.audit.op.backup:set_retention",
  "backup:clear_retention": "communitySettings.audit.op.backup:clear_retention",
  "backup:quarantine": "communitySettings.audit.op.backup:quarantine",
  "snapshot:quarantine": "communitySettings.audit.op.snapshot:quarantine",
  "backup:mark_unreadable": "communitySettings.audit.op.backup:mark_unreadable",
  "backup:delete_dangling": "communitySettings.audit.op.backup:delete_dangling",
  "file:write": "communitySettings.audit.op.file:write",
  "file:rollback": "communitySettings.audit.op.file:rollback",
  "file:upload": "communitySettings.audit.op.file:upload",
  "file:download": "communitySettings.audit.op.file:download",
  "file:rename": "communitySettings.audit.op.file:rename",
  "file:delete": "communitySettings.audit.op.file:delete",
  "file:mkdir": "communitySettings.audit.op.file:mkdir",
  "file:search": "communitySettings.audit.op.file:search",
  "version:refresh": "communitySettings.audit.op.version:refresh",
  "version:jar_gc": "communitySettings.audit.op.version:jar_gc",
  "worker:drain_set": "communitySettings.audit.op.worker:drain_set",
  "worker:drain_clear": "communitySettings.audit.op.worker:drain_clear",
  "group:create": "communitySettings.audit.op.group:create",
  "group:update": "communitySettings.audit.op.group:update",
  "group:delete": "communitySettings.audit.op.group:delete",
  "group:player_add": "communitySettings.audit.op.group:player_add",
  "group:player_remove": "communitySettings.audit.op.group:player_remove",
  "group:attach": "communitySettings.audit.op.group:attach",
  "group:detach": "communitySettings.audit.op.group:detach",
  "schedule:create": "communitySettings.audit.op.schedule:create",
  "schedule:update": "communitySettings.audit.op.schedule:update",
  "schedule:delete": "communitySettings.audit.op.schedule:delete",
  "schedule:run": "communitySettings.audit.op.schedule:run",
  "resource_pack:upload": "communitySettings.audit.op.resource_pack:upload",
  "resource_pack:delete": "communitySettings.audit.op.resource_pack:delete",
  "resource_pack:download": "communitySettings.audit.op.resource_pack:download",
  "resource_pack:assign": "communitySettings.audit.op.resource_pack:assign",
  "resource_pack:unassign": "communitySettings.audit.op.resource_pack:unassign",
  "plugin:install": "communitySettings.audit.op.plugin:install",
  "plugin:remove": "communitySettings.audit.op.plugin:remove",
  "plugin:enable": "communitySettings.audit.op.plugin:enable",
  "plugin:disable": "communitySettings.audit.op.plugin:disable",
  "plugin:update": "communitySettings.audit.op.plugin:update",
  "plugin:set_side": "communitySettings.audit.op.plugin:set_side",
  "plugin:resolve": "communitySettings.audit.op.plugin:resolve",
};

// The `target_type` prefixes (TARGET_* in operations.py), mapped to label keys.
const TARGET_TYPE_LABEL_KEY: Record<string, TranslationKey> = {
  community: "communitySettings.audit.targetType.community",
  user: "communitySettings.audit.targetType.user",
  role: "communitySettings.audit.targetType.role",
  grant: "communitySettings.audit.targetType.grant",
  server: "communitySettings.audit.targetType.server",
  backup: "communitySettings.audit.targetType.backup",
  worker: "communitySettings.audit.targetType.worker",
  file: "communitySettings.audit.targetType.file",
  group: "communitySettings.audit.targetType.group",
  resource_pack: "communitySettings.audit.targetType.resource_pack",
  schedule: "communitySettings.audit.targetType.schedule",
  plugin: "communitySettings.audit.targetType.plugin",
};

// Human-readable label for an audit `operation` code; an unknown code falls
// back to its raw value. Display-only — filtering uses the raw code.
export function operationLabel(operation: string): string {
  const key = OPERATION_LABEL_KEY[operation];
  return key === undefined ? operation : t(key);
}

// Human-readable label for a `target_type` prefix (file/user/server/…); an
// unmapped value falls back to the raw type, like operationLabel.
export function targetTypeLabel(targetType: string): string {
  const key = TARGET_TYPE_LABEL_KEY[targetType];
  return key === undefined ? targetType : t(key);
}

// The audit `outcome` values the backend records (the Outcome enum in api
// audit/domain/events.py), mapped to their label keys.
const OUTCOME_LABEL_KEY: Record<string, TranslationKey> = {
  success: "communitySettings.audit.outcome.success",
  denied: "communitySettings.audit.outcome.denied",
  error: "communitySettings.audit.outcome.error",
};

// Human-readable label for an audit `outcome`; an unmapped value falls back to
// the raw value, like operationLabel.
function outcomeLabel(outcome: string): string {
  const key = OUTCOME_LABEL_KEY[outcome];
  return key === undefined ? outcome : t(key);
}

// One page; the API caps a single query at 200 and defaults to 50 (audit.py).
export const PAGE_SIZE = 50;

// The text/datetime filters shared by both audit views (the global view adds a
// community filter alongside these). `since`/`until` are naive datetime-local
// wall-clock strings; the caller converts them to UTC instants via
// {@link applyAuditParams}.
export interface AuditFilters {
  operation: string;
  actor: string;
  since: string;
  until: string;
}

export const EMPTY_FILTERS: AuditFilters = {
  operation: "",
  actor: "",
  since: "",
  until: "",
};

// The hyphenated UUID form, which the backend's `actor` query param parses.
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isUuid(value: string): boolean {
  return UUID_RE.test(value);
}

// Map the applied text/datetime filters onto the shared query params both audit
// endpoints declare. Blank filters are omitted. The datetime-local inputs are
// naive local wall-clock; the backend compares against tz-aware UTC, so the
// local instant is converted to a UTC ISO string.
export function applyAuditParams(
  params: URLSearchParams,
  filters: AuditFilters,
): void {
  if (filters.operation.trim() !== "") {
    params.set("operation", filters.operation.trim());
  }
  if (filters.actor.trim() !== "") {
    params.set("actor", filters.actor.trim());
  }
  if (filters.since !== "") {
    const d = new Date(filters.since);
    if (!Number.isNaN(d.getTime())) {
      params.set("since", d.toISOString());
    }
  }
  if (filters.until !== "") {
    const d = new Date(filters.until);
    if (!Number.isNaN(d.getTime())) {
      params.set("until", d.toISOString());
    }
  }
}

// The filters a table row fills with its own value, and the ids of their inputs,
// where focus goes then: the row can be gone from the filtered list.
export type RowFilter = "operation" | "actor";
const ROW_FILTER_INPUT_ID: Record<RowFilter, string> = {
  operation: "audit-filter-operation",
  actor: "audit-filter-actor",
};

// The operation/actor/since/until inputs shared by both views. The community
// filter (global view only) is rendered by the caller before these. Strings come
// from the communitySettings.audit.* dictionary, reused across both views.
export function AuditFilterFields({
  draft,
  actorError,
  onChange,
}: {
  draft: AuditFilters;
  actorError: boolean;
  onChange: (next: AuditFilters) => void;
}) {
  const actorErrorId = useId();
  return (
    <>
      <label className="field">
        {t("communitySettings.audit.filterOperation")}
        <input
          id={ROW_FILTER_INPUT_ID.operation}
          type="text"
          value={draft.operation}
          placeholder={t("communitySettings.audit.filterOperationPlaceholder")}
          onChange={(e) => onChange({ ...draft, operation: e.target.value })}
        />
      </label>
      <label className="field">
        {t("communitySettings.audit.filterActor")}
        <input
          id={ROW_FILTER_INPUT_ID.actor}
          type="text"
          aria-label={t("communitySettings.audit.filterActor")}
          {...fieldErrorProps(actorError && actorErrorId)}
          value={draft.actor}
          placeholder={t("communitySettings.audit.filterActorPlaceholder")}
          onChange={(e) => onChange({ ...draft, actor: e.target.value })}
        />
        {actorError ? (
          <FieldError id={actorErrorId}>
            {t("communitySettings.audit.filterActorInvalid")}
          </FieldError>
        ) : null}
      </label>
      <label className="field">
        {t("communitySettings.audit.filterSince")}
        <input
          type="datetime-local"
          value={draft.since}
          onChange={(e) => onChange({ ...draft, since: e.target.value })}
        />
      </label>
      <label className="field">
        {t("communitySettings.audit.filterUntil")}
        <input
          type="datetime-local"
          value={draft.until}
          onChange={(e) => onChange({ ...draft, until: e.target.value })}
        />
      </label>
    </>
  );
}

// The audit-record table. The global view passes `showCommunity` to add a
// Community column (the community-scoped view omits it: every row is the same
// community). `onFilter` applies a row's own value as a filter.
export function AuditTable({
  records,
  onFilter,
  showCommunity = false,
}: {
  records: AuditRecordResponse[];
  onFilter: (filter: RowFilter, value: string) => void;
  showCommunity?: boolean;
}) {
  // Keyed per view: the global view's extra Community column shifts column
  // indices, so the two persist widths independently.
  const storageKey = showCommunity
    ? "mcsd.colw.audit-global"
    : "mcsd.colw.audit";
  return (
    <ResizableTable storageKey={storageKey} className="data">
      <thead>
        <tr>
          <th>{t("communitySettings.audit.colTime")}</th>
          {showCommunity ? <th>{t("admin.audit.colCommunity")}</th> : null}
          <th>{t("communitySettings.audit.colActor")}</th>
          <th>{t("communitySettings.audit.colOperation")}</th>
          <th>{t("communitySettings.audit.colOutcome")}</th>
          <th>{t("communitySettings.audit.colTarget")}</th>
        </tr>
      </thead>
      <tbody>
        {records.map((entry) => (
          <AuditRow
            key={entry.id}
            entry={entry}
            onFilter={onFilter}
            showCommunity={showCommunity}
          />
        ))}
      </tbody>
    </ResizableTable>
  );
}

function AuditRow({
  entry,
  onFilter,
  showCommunity,
}: {
  entry: AuditRecordResponse;
  onFilter: (filter: RowFilter, value: string) => void;
  showCommunity: boolean;
}) {
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  const filterBy = (filter: RowFilter, value: string) => {
    onFilter(filter, value);
    document.getElementById(ROW_FILTER_INPUT_ID[filter])?.focus();
  };
  // Raw "type:id" target (type/id alone shown bare), kept verbatim for the
  // hover title; the displayed type prefix is humanized and the id is shown as
  // a resolved name when the backend supplies one, falling back to the raw id
  // otherwise.
  const rawTarget = [entry.target_type, entry.target_id]
    .filter((part) => part !== null)
    .join(":");
  const targetIdPart = entry.target_name ?? entry.target_id;
  const displayTarget =
    entry.target_type !== null
      ? [targetTypeLabel(entry.target_type), targetIdPart]
          .filter((part) => part !== null)
          .join(": ")
      : (targetIdPart ?? rawTarget);
  // The actor's resolved username if available, else the raw id. A row with
  // no actor is told apart by its operation: an `auth:` one is a failed
  // sign-in, a refresh or a sign-out, whose user the API does not record; any
  // other was written by the system, such as a scheduled run.
  const actor =
    entry.actor_username ??
    entry.actor_id ??
    (entry.operation.startsWith("auth:")
      ? t("communitySettings.audit.unknownActor")
      : t("communitySettings.audit.systemActor"));
  // The actor's raw id stays discoverable on hover; a row with no actor has none.
  const actorTitle = entry.actor_id ?? actor;
  // The community's resolved name if available, else the raw id.
  const community = entry.community_name ?? entry.community_id;
  const targetText = rawTarget === "" ? "—" : displayTarget;
  const time = new Date(entry.created_at).toLocaleString();
  // `title` reveals the raw id on hover, which no key does. The two values the
  // filters take, the actor id and the operation code, are text in the details
  // row, which the time opens. The Operation cell has no `title`, so it wraps
  // rather than being cut (shell.css): a cut label can lose the word that tells
  // two operations apart.
  return (
    <>
      <tr>
        <td>
          <button
            type="button"
            className="audit-details-toggle"
            aria-expanded={open}
            aria-controls={open ? detailsId : undefined}
            aria-label={t("communitySettings.audit.details", { time })}
            onClick={() => setOpen((prev) => !prev)}
          >
            <span aria-hidden="true">{open ? "▾" : "▸"}</span> {time}
          </button>
        </td>
        {showCommunity ? (
          <td title={entry.community_id ?? undefined}>{community ?? "—"}</td>
        ) : null}
        <td title={actorTitle}>{actor}</td>
        <td>{operationLabel(entry.operation)}</td>
        <td>{outcomeLabel(entry.outcome)}</td>
        <td title={rawTarget === "" ? undefined : rawTarget}>{targetText}</td>
      </tr>
      {open && (
        <tr id={detailsId} className="audit-details">
          <td colSpan={showCommunity ? 6 : 5}>
            {entry.actor_id !== null && (
              <div>
                {t("communitySettings.audit.filterActor")}{" "}
                <code>{entry.actor_id}</code>
                <button
                  type="button"
                  className="btn sm ghost"
                  onClick={() => filterBy("actor", entry.actor_id ?? "")}
                >
                  {t("communitySettings.audit.filterByActor")}
                </button>
              </div>
            )}
            <div>
              {t("communitySettings.audit.operationCode")}{" "}
              <code>{entry.operation}</code>
              <button
                type="button"
                className="btn sm ghost"
                onClick={() => filterBy("operation", entry.operation)}
              >
                {t("communitySettings.audit.filterByOperation")}
              </button>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

// Prev/Next paging over the limit/offset window (no total: a full page implies
// there may be more). Shared by both views.
export function AuditPaging({
  offset,
  hasNext,
  isFetching,
  onPrev,
  onNext,
}: {
  offset: number;
  hasNext: boolean;
  isFetching: boolean;
  onPrev: () => void;
  onNext: () => void;
}) {
  return (
    <div className="audit-paging">
      <ActionButton
        type="button"
        className="btn sm ghost"
        disabled={offset === 0 || isFetching}
        onClick={onPrev}
      >
        {t("communitySettings.audit.prev")}
      </ActionButton>
      <ActionButton
        type="button"
        className="btn sm ghost"
        disabled={!hasNext || isFetching}
        onClick={onNext}
      >
        {t("communitySettings.audit.next")}
      </ActionButton>
    </div>
  );
}
