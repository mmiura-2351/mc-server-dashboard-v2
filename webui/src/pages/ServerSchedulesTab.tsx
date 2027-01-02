/**
 * Server detail — Schedules tab (WEBUI_SPEC.md 6.13).
 *
 * A per-server table of schedules (name / action / cadence / timezone / enabled
 * / last-run / next-run), a create-edit dialog, an enable/disable toggle,
 * delete, and a run-history view.
 *
 * Reads need `schedule:read`; writes need `schedule:manage` **and** the
 * action's own permission (`command`→`server:command`,
 * `start/stop/restart`→`server:{start,stop,restart}`,
 * `backup`→`backup:schedule`). The API checks these when a schedule is written,
 * not when it runs. The create dialog offers only the actions the caller may
 * run; edit/toggle/delete of an existing row require the same gate on that
 * row's action. The action is immutable — to change it, delete and recreate (so
 * the action select is disabled when editing). Warning steps (stop/restart
 * only) broadcast a fixed `say`, so they need no extra permission.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router";
import { backupStatsKey, backupsKey } from "../api/backupQueryKeys.ts";
import { ApiError, api } from "../api/client.ts";
import {
  MAX_CONSOLE_LINE_BYTES,
  MAX_INTERVAL_SECONDS,
  MAX_NAME_LENGTH,
  MAX_RETENTION_COUNT,
  MAX_WARNING_MESSAGE_BYTES,
  nameFits,
  trimAsApi,
  utf8ByteLength,
} from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import { schedulesKey } from "../api/scheduleQueryKeys.ts";
import type { components } from "../api/schema";
import { fieldErrorsFromValidation } from "../api/validationErrors.ts";
import { ActionCheckbox } from "../components/ActionControl.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { ResizableTable } from "../components/ResizableColumns.tsx";
import { revealFocused } from "../components/revealFocused.ts";
import { useToast } from "../components/Toast.tsx";
import { getLanguage, type TranslationKey, t } from "../i18n/index.ts";
import type { PermissionCode } from "../permissions/catalog.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { serverKey } from "./serverKey.ts";
import {
  backupsGrowUnbounded,
  UnboundedBackupsWarning,
} from "./unboundedBackups.tsx";
import { serversKey } from "./useCommunityEvents.ts";

type ServerResponse = components["schemas"]["ServerResponse"];
type ScheduleResponse = components["schemas"]["ScheduleResponse"];
type ScheduleRunResponse = components["schemas"]["ScheduleRunResponse"];
type ScheduleAction = components["schemas"]["ScheduleAction"];
type ScheduleRunOutcome = components["schemas"]["ScheduleRunOutcome"];
type CreateScheduleRequest = components["schemas"]["CreateScheduleRequest"];
type UpdateScheduleRequest = components["schemas"]["UpdateScheduleRequest"];

const ACTIONS: readonly ScheduleAction[] = [
  "command",
  "start",
  "stop",
  "restart",
  "backup",
];

/** The action's own permission, the Layer-2 half of the write gate. */
const ACTION_PERMISSION: Record<ScheduleAction, PermissionCode> = {
  command: "server:command",
  start: "server:start",
  stop: "server:stop",
  restart: "server:restart",
  backup: "backup:schedule",
};

/** Actions whose pre-action player warnings are editable. */
const WARNING_ACTIONS: ReadonlySet<ScheduleAction> = new Set([
  "stop",
  "restart",
]);

const MAX_WARNING_STEPS = 5;
const MIN_OFFSET_MINUTES = 1;
const MAX_OFFSET_MINUTES = 120;

const ACTION_LABEL: Record<ScheduleAction, TranslationKey> = {
  command: "schedules.action.command",
  start: "schedules.action.start",
  stop: "schedules.action.stop",
  restart: "schedules.action.restart",
  backup: "schedules.action.backup",
};

const OUTCOME_LABEL: Record<ScheduleRunOutcome, TranslationKey> = {
  success: "schedules.runs.outcome.success",
  failure: "schedules.runs.outcome.failure",
  skipped: "schedules.runs.outcome.skipped",
  unknown: "schedules.runs.outcome.unknown",
};

/** Curated short list of major IANA zones for the timezone select. */
function supportedTimeZones(): readonly string[] {
  return [
    "UTC",
    "Asia/Tokyo",
    "America/New_York",
    "America/Chicago",
    "America/Los_Angeles",
    "Europe/London",
    "Europe/Berlin",
  ];
}

const TIMEZONES = supportedTimeZones();

/** Run-history query key for one schedule. */
function runsKey(communityId: string, serverId: string, scheduleId: string) {
  return ["schedules", communityId, serverId, scheduleId, "runs"] as const;
}

/**
 * The list with `saved` in it: in place of its old self, or where its new name
 * puts it, as the API lists schedules by name.
 */
function withSchedule(
  schedules: readonly ScheduleResponse[],
  saved: ScheduleResponse,
): ScheduleResponse[] {
  if (schedules.some((s) => s.id === saved.id && s.name === saved.name)) {
    return schedules.map((s) => (s.id === saved.id ? saved : s));
  }
  const others = schedules.filter((s) => s.id !== saved.id);
  const next = others.findIndex((s) => s.name.localeCompare(saved.name) > 0);
  const at = next === -1 ? others.length : next;
  return [...others.slice(0, at), saved, ...others.slice(at)];
}

/**
 * Day-of-week labels keyed by ISO number (1=Mon, 7=Sun) for both the builder
 * UI and the humanized cadence display.
 */
const DAY_LABELS: Record<number, TranslationKey> = {
  1: "schedules.dialog.day.mon",
  2: "schedules.dialog.day.tue",
  3: "schedules.dialog.day.wed",
  4: "schedules.dialog.day.thu",
  5: "schedules.dialog.day.fri",
  6: "schedules.dialog.day.sat",
  7: "schedules.dialog.day.sun",
};

/** ISO day numbers in display order (Mon–Sun). */
const DAY_NUMBERS: readonly number[] = [1, 2, 3, 4, 5, 6, 7];

/**
 * Parse a cron expression that matches the Daily/Weekly pattern (`M H * * D`
 * where D is `*` or a comma-separated list of 0–7 day numbers). Returns null
 * for unrecognized patterns. Handles both 0 and 7 as Sunday.
 */
function parseDailyWeeklyCron(
  expr: string,
): { minute: number; hour: number; days: number[] | null } | null {
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return null;
  const [minuteStr, hourStr, dom, month, dow] = parts;
  if (dom !== "*" || month !== "*") return null;
  const minute = Number(minuteStr);
  const hour = Number(hourStr);
  if (!Number.isInteger(minute) || minute < 0 || minute > 59) return null;
  if (!Number.isInteger(hour) || hour < 0 || hour > 23) return null;
  if (dow === "*") {
    return { minute, hour, days: null }; // every day
  }
  // Parse comma-separated day numbers (0–7, where 0 and 7 are Sunday).
  const dayStrs = dow.split(",");
  const days: number[] = [];
  for (const d of dayStrs) {
    const n = Number(d);
    if (!Number.isInteger(n) || n < 0 || n > 7) return null;
    // Normalize: 0 → 7 (Sunday in ISO)
    days.push(n === 0 ? 7 : n);
  }
  // Deduplicate and sort (ISO order).
  const unique = [...new Set(days)].sort((a, b) => a - b);
  return { minute, hour, days: unique };
}

/** Compose a cron expression from the Daily/Weekly builder state. */
function composeDailyWeeklyCron(
  hour: number,
  minute: number,
  days: number[] | null,
): string {
  const dow = days === null || days.length === 7 ? "*" : days.join(",");
  return `${minute} ${hour} * * ${dow}`;
}

/** Join a list of strings with locale-aware separators (e.g. ", " for en, "、" for ja). */
function joinDayNames(names: string[]): string {
  try {
    return new Intl.ListFormat(getLanguage(), { type: "conjunction" }).format(
      names,
    );
  } catch {
    return names.join(", ");
  }
}

/** Format hour:minute as HH:MM. */
function formatTime(hour: number, minute: number): string {
  return `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
}

/** Human-readable cadence: an interval as "every N …", or the cron expression. */
function humanizeCadence(schedule: ScheduleResponse): string {
  if (schedule.cron !== null) {
    const parsed = parseDailyWeeklyCron(schedule.cron);
    if (parsed !== null) {
      const time = formatTime(parsed.hour, parsed.minute);
      if (parsed.days === null) {
        return t("schedules.cadence.dailyAt", { time });
      }
      const dayNames = joinDayNames(parsed.days.map((d) => t(DAY_LABELS[d])));
      return t("schedules.cadence.daysAt", { days: dayNames, time });
    }
    return t("schedules.cadence.cron", { cron: schedule.cron });
  }
  if (schedule.interval_seconds !== null) {
    const seconds = schedule.interval_seconds;
    if (seconds % 3600 === 0) {
      return t("schedules.cadence.everyHours", { count: seconds / 3600 });
    }
    if (seconds % 60 === 0) {
      return t("schedules.cadence.everyMinutes", { count: seconds / 60 });
    }
    return t("schedules.cadence.everySeconds", { count: seconds });
  }
  return t("schedules.none");
}

export function ServerSchedulesTab({
  server,
  communityId,
  can,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
}) {
  const serverId = server.id;
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const [dialog, setDialog] = useState<
    { mode: "create" } | { mode: "edit"; schedule: ScheduleResponse } | null
  >(null);
  const [deleteTarget, setDeleteTarget] = useState<ScheduleResponse | null>(
    null,
  );
  const [historyTarget, setHistoryTarget] = useState<ScheduleResponse | null>(
    null,
  );

  const canRead = can("schedule:read", { serverId });
  const canManage = can("schedule:manage", { serverId });
  const canAction = (action: ScheduleAction) =>
    can(ACTION_PERMISSION[action], { serverId });
  // The create dialog offers only actions the caller may run (anti-escalation),
  // so a schedule:manage holder with no action permission cannot create at all.
  const permittedActions = ACTIONS.filter(canAction);
  const canCreate = canManage && permittedActions.length > 0;
  const canReadBackups = can("backup:read", { serverId });
  // The keep-all warning links to the Backups tab's retention editor, which
  // needs both (WEBUI_SPEC.md 6.7); without them it shows the text alone.
  const canSetRetention =
    canReadBackups && can("backup:schedule", { serverId });
  // The warning reads the server, not the schedule list, so a member who cannot
  // read schedules but can read backups gets it too.
  const unboundedWarning = (canRead || canReadBackups) &&
    backupsGrowUnbounded(server) && (
      <UnboundedBackupsWarning>
        {canSetRetention && (
          <Link to="#backups">{t("schedules.retentionWarning.link")}</Link>
        )}
      </UnboundedBackupsWarning>
    );

  const listQuery = useQuery({
    queryKey: schedulesKey(communityId, serverId),
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/schedules",
          { community_id: communityId, server_id: serverId },
        ),
        { signal },
      ),
  });

  const refresh = () => {
    queryClient.invalidateQueries({
      queryKey: schedulesKey(communityId, serverId),
    });
    // The server read says whether a backup schedule is enabled, so the
    // keep-all warning follows this tab's own writes without waiting on their
    // status frame.
    queryClient.invalidateQueries({
      queryKey: serverKey(communityId, serverId),
    });
  };

  // Show the schedule a write answered with, and refetch in the background. The
  // refetch cancels a read already in flight, which may be older.
  const onSaved = (saved: ScheduleResponse) => {
    queryClient.setQueryData<ScheduleResponse[]>(
      schedulesKey(communityId, serverId),
      (schedules) => schedules && withSchedule(schedules, saved),
    );
    refresh();
  };

  const onError = (error: unknown) => {
    if (onForbidden(error)) {
      return;
    }
    // A schedule another member deleted: no retry can change it, so the list is
    // read again.
    if (error instanceof ApiError && error.reason === "not_found") {
      showToast(t("schedules.error.gone"), "error");
      refresh();
      return;
    }
    showToast(t("schedules.error.generic"), "error");
  };

  const toggle = useMutation({
    mutationFn: (schedule: ScheduleResponse) =>
      api.patch(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}",
          {
            community_id: communityId,
            server_id: serverId,
            schedule_id: schedule.id,
          },
        ),
        { body: JSON.stringify({ enabled: !schedule.enabled }) },
      ),
    onSuccess: (saved, schedule) => {
      showToast(
        t(
          schedule.enabled
            ? "schedules.toggle.disabled"
            : "schedules.toggle.enabled",
        ),
        "success",
      );
      onSaved(saved);
    },
    onError,
  });

  const remove = useMutation({
    mutationFn: (schedule: ScheduleResponse) =>
      api.delete(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}",
          {
            community_id: communityId,
            server_id: serverId,
            schedule_id: schedule.id,
          },
        ),
      ),
    onSuccess: () => {
      showToast(t("schedules.deleted"), "success");
      refresh();
    },
    onError,
  });

  if (!canRead) {
    return (
      <>
        {unboundedWarning}
        <p className="sub">{t("schedules.noRead")}</p>
      </>
    );
  }
  if (listQuery.isPending) {
    return <p className="sub">{t("schedules.loading")}</p>;
  }
  // Error only when there is nothing to show (an initial load failed); a failed
  // background refetch retains `data` so the cached page keeps rendering.
  if (listQuery.data === undefined) {
    return <p className="field-error">{t("schedules.loadError")}</p>;
  }

  const schedules = listQuery.data;

  return (
    <section className="schedules">
      {unboundedWarning}
      {canCreate && (
        <div className="schedules-toolbar">
          <button
            type="button"
            className="btn primary"
            onClick={() => setDialog({ mode: "create" })}
          >
            {t("schedules.create")}
          </button>
        </div>
      )}

      <div className="card schedules-table" ref={revealFocused}>
        <ResizableTable storageKey="mcsd.colw.schedules" className="data">
          <thead>
            <tr>
              <th>{t("schedules.col.name")}</th>
              <th>{t("schedules.col.action")}</th>
              <th>{t("schedules.col.cadence")}</th>
              <th>{t("schedules.col.timezone")}</th>
              <th>{t("schedules.col.enabled")}</th>
              <th>{t("schedules.col.lastRun")}</th>
              <th>{t("schedules.col.nextRun")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {schedules.length === 0 ? (
              <tr>
                <td colSpan={8} className="sub">
                  {t("schedules.empty")}
                </td>
              </tr>
            ) : (
              schedules.map((schedule) => {
                const action = schedule.action as ScheduleAction;
                const canWrite = canManage && canAction(action);
                // Fall back to the raw value for an action outside the known
                // enum, mirroring the run-outcome badge.
                const actionLabel = ACTION_LABEL[action];
                return (
                  <tr key={schedule.id}>
                    <td>{schedule.name}</td>
                    <td>
                      <span className="badge">
                        {actionLabel !== undefined
                          ? t(actionLabel)
                          : schedule.action}
                      </span>
                    </td>
                    <td>{humanizeCadence(schedule)}</td>
                    <td title={schedule.timezone}>{schedule.timezone}</td>
                    <td>
                      <ActionCheckbox
                        checked={schedule.enabled}
                        disabled={!canWrite || toggle.isPending}
                        aria-label={t("schedules.enabledLabel", {
                          name: schedule.name,
                        })}
                        onChange={() => toggle.mutate(schedule)}
                      />
                    </td>
                    <td>
                      {schedule.last_run_at !== null
                        ? formatInTimezone(
                            schedule.last_run_at,
                            schedule.timezone,
                          )
                        : t("schedules.none")}
                    </td>
                    <td>
                      {schedule.next_run_at !== null
                        ? formatInTimezone(
                            schedule.next_run_at,
                            schedule.timezone,
                          )
                        : t("schedules.none")}
                    </td>
                    <td className="row-actions">
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => setHistoryTarget(schedule)}
                      >
                        {t("schedules.history")}
                      </button>
                      {canWrite && (
                        <>
                          <button
                            type="button"
                            className="btn sm"
                            onClick={() =>
                              setDialog({ mode: "edit", schedule })
                            }
                          >
                            {t("schedules.edit")}
                          </button>
                          <button
                            type="button"
                            className="btn sm danger"
                            onClick={() => setDeleteTarget(schedule)}
                          >
                            {t("schedules.delete")}
                          </button>
                        </>
                      )}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </ResizableTable>
      </div>

      {dialog !== null && (
        <ScheduleDialog
          communityId={communityId}
          serverId={serverId}
          permittedActions={permittedActions}
          retentionUnset={server.backup_retention == null}
          canReadBackups={can("backup:read", { serverId })}
          existing={dialog.mode === "edit" ? dialog.schedule : null}
          onSaved={onSaved}
          onClose={() => setDialog(null)}
        />
      )}

      {deleteTarget !== null && (
        <Modal
          open={true}
          title={t("schedules.deleteDialog.title")}
          onClose={() => setDeleteTarget(null)}
          footer={
            <>
              <button
                type="button"
                className="btn ghost"
                onClick={() => setDeleteTarget(null)}
              >
                {t("common.cancel")}
              </button>
              <button
                type="button"
                className="btn danger"
                disabled={remove.isPending}
                onClick={() => {
                  const target = deleteTarget;
                  setDeleteTarget(null);
                  remove.mutate(target);
                }}
              >
                {t("schedules.deleteDialog.confirm")}
              </button>
            </>
          }
        >
          <p>{t("schedules.deleteDialog.body", { name: deleteTarget.name })}</p>
        </Modal>
      )}

      {historyTarget !== null && (
        <RunHistoryDialog
          communityId={communityId}
          serverId={serverId}
          schedule={historyTarget}
          onClose={() => setHistoryTarget(null)}
        />
      )}
    </section>
  );
}

interface WarningStepForm {
  offset: string;
  message: string;
  /** The fields the last refusal was about. */
  refused?: { offset: boolean; message: boolean };
}

function warningOffsetFits(step: WarningStepForm): boolean {
  const offset = Number(step.offset);
  return (
    Number.isInteger(offset) &&
    offset >= MIN_OFFSET_MINUTES &&
    offset <= MAX_OFFSET_MINUTES
  );
}

// The fields the API refuses in steps the form let through: a message that is
// only spaces, else the offsets that are equal, else all of them, since one is
// not shorter than the interval.
function apiRefusedWarnings(steps: WarningStepForm[]) {
  const blank = (step: WarningStepForm) => step.message.trim() === "";
  const repeated = (step: WarningStepForm) =>
    steps.filter((other) => Number(other.offset) === Number(step.offset))
      .length > 1;
  return (step: WarningStepForm) => ({
    message: blank(step),
    offset: !steps.some(blank) && (repeated(step) || !steps.some(repeated)),
  });
}

/**
 * Create/edit dialog. On create the action select is gated to the permitted
 * actions; on edit it is disabled (the action is immutable — delete and
 * recreate to change it). The cadence is a `cron` XOR `interval` choice; the
 * command line shows only for `command`; the warning-steps editor only for
 * `stop`/`restart`; the only-while-running option only for `backup`, and on
 * create, for a server with no retention policy, a retention step too. Server
 * validation errors map to inline field messages.
 */
function ScheduleDialog({
  communityId,
  serverId,
  permittedActions,
  retentionUnset,
  canReadBackups,
  existing,
  onSaved,
  onClose,
}: {
  communityId: string;
  serverId: string;
  permittedActions: readonly ScheduleAction[];
  retentionUnset: boolean;
  canReadBackups: boolean;
  existing: ScheduleResponse | null;
  onSaved: (saved: ScheduleResponse) => void;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const editing = existing !== null;

  const initialAction: ScheduleAction = existing
    ? (existing.action as ScheduleAction)
    : (permittedActions[0] ?? "backup");
  const [action, setAction] = useState<ScheduleAction>(initialAction);
  const [name, setName] = useState(existing?.name ?? "");
  // An unchanged name is not sent, nor checked, so a schedule stored with a
  // name longer than the limit can still have its other fields edited.
  const sendName = existing === null || name !== existing.name;
  // Detect the initial cadence mode: if the existing cron matches the
  // Daily/Weekly pattern, open in that mode; otherwise raw cron or interval.
  const existingParsed =
    existing?.cron != null ? parseDailyWeeklyCron(existing.cron) : null;
  const [cadenceMode, setCadenceMode] = useState<
    "interval" | "dailyWeekly" | "cron"
  >(
    existingParsed !== null
      ? "dailyWeekly"
      : existing?.cron !== null && existing?.cron !== undefined
        ? "cron"
        : "interval",
  );
  const initialInterval =
    existing?.interval_seconds != null
      ? intervalToForm(existing.interval_seconds)
      : { value: "60", unit: "minutes" as const };
  const [intervalValue, setIntervalValue] = useState(initialInterval.value);
  const [intervalUnit, setIntervalUnit] = useState<"minutes" | "hours">(
    initialInterval.unit,
  );
  const [cron, setCron] = useState(existing?.cron ?? "");
  // Daily/Weekly builder state.
  const [dwRepeat, setDwRepeat] = useState<"everyDay" | "specificDays">(
    existingParsed?.days != null ? "specificDays" : "everyDay",
  );
  const [dwDays, setDwDays] = useState<Set<number>>(
    new Set(existingParsed?.days ?? []),
  );
  const [dwHour, setDwHour] = useState(String(existingParsed?.hour ?? 0));
  const [dwMinute, setDwMinute] = useState(String(existingParsed?.minute ?? 0));
  const [timezone, setTimezone] = useState(existing?.timezone ?? "UTC");
  const [enabled, setEnabled] = useState(existing?.enabled ?? true);
  const [command, setCommand] = useState(existing?.command ?? "");
  // Backup only: a new backup schedule defaults to on.
  const [onlyWhenRunning, setOnlyWhenRunning] = useState(
    existing?.only_when_running ?? true,
  );
  const [warnings, setWarnings] = useState<WarningStepForm[]>(
    (existing?.warning_steps ?? []).map((step) => ({
      offset: String(step.offset_minutes),
      message: step.message,
    })),
  );
  // A backup schedule on a server with no retention policy keeps every backup
  // it takes. Creating one offers keep-last 7, with keep all as the opt-out;
  // the policy is set through the retention endpoint once the schedule exists.
  // Creating a backup schedule needs backup:schedule, the same permission the
  // retention endpoint does.
  const showRetention = !editing && action === "backup" && retentionUnset;
  const [retentionMode, setRetentionMode] = useState<"keepLast" | "none">(
    "keepLast",
  );
  const [keepLast, setKeepLast] = useState("7");
  // A whole number from 1 to MAX_RETENTION_COUNT, or null for any other input.
  const keepLastN =
    keepLast.trim() !== "" &&
    Number.isInteger(Number(keepLast)) &&
    Number(keepLast) >= 1 &&
    Number(keepLast) <= MAX_RETENTION_COUNT
      ? Number(keepLast)
      : null;
  // Keep-last N deletes the server's scheduled backups beyond N as soon as it
  // is set, so the step counts them from the backups list (backup:read) and
  // asks for a confirmation unless it knows nothing is deleted. Without the
  // permission, while the list loads, or when it fails, the count is unknown
  // (null) and the confirmation is still asked for. The Backups tab shares
  // this cache, so only a read that succeeded since the dialog opened counts:
  // a list cached before it may be out of date.
  const backupsQuery = useQuery({
    queryKey: backupsKey(communityId, serverId),
    enabled: showRetention && canReadBackups,
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers/{server_id}/backups", {
          community_id: communityId,
          server_id: serverId,
        }),
        { signal },
      ),
  });
  // A scheduled backup of unknown size is not counted. The listing has tried to
  // size it, so the store reports its archive missing: it ranks behind every
  // sized one and the prune does not delete it. The backups beyond N are then
  // the sized ones beyond N.
  const scheduledBackups =
    canReadBackups && backupsQuery.isSuccess && backupsQuery.isFetchedAfterMount
      ? backupsQuery.data.backups.filter(
          (backup) =>
            backup.source === "scheduled" && backup.size_bytes !== null,
        ).length
      : null;
  const pruneCount =
    scheduledBackups === null || keepLastN === null
      ? null
      : Math.max(0, scheduledBackups - keepLastN);
  const confirmPrune =
    showRetention &&
    retentionMode === "keepLast" &&
    keepLastN !== null &&
    pruneCount !== 0;
  // The confirmation holds only for the count it was given: a new count, or a
  // new number to keep, asks again. A confirmation the count no longer
  // matches is dropped, so a count that comes back to it asks again too.
  const pruneKey = pruneCount ?? "unknown";
  const [pruneConfirmedFor, setPruneConfirmedFor] = useState<
    number | "unknown" | null
  >(null);
  if (pruneConfirmedFor !== null && pruneConfirmedFor !== pruneKey) {
    setPruneConfirmedFor(null);
  }
  const pruneConfirmed = pruneConfirmedFor === pruneKey;
  const pruneLineId = useId();

  const [nameError, setNameError] = useState<string | null>(null);
  const [cadenceError, setCadenceError] = useState<string | null>(null);
  const [timezoneError, setTimezoneError] = useState<string | null>(null);
  const [commandError, setCommandError] = useState<string | null>(null);
  const [warningError, setWarningError] = useState<string | null>(null);
  const [retentionError, setRetentionError] = useState<string | null>(null);
  // Counts each Save and each answer that refuses one, for the dialog to bring
  // the error either raises into view.
  const [attempts, setAttempts] = useState(0);

  const nameErrorId = useId();
  const cadenceErrorId = useId();
  const noDaysErrorId = useId();
  const timezoneErrorId = useId();
  const commandErrorId = useId();
  const warningErrorId = useId();
  const retentionErrorId = useId();
  const [previewError, setPreviewError] = useState<PreviewError | null>(null);
  const previewErrorId = useId();

  const showWarnings = WARNING_ACTIONS.has(action);
  const noDaysSelected =
    cadenceMode === "dailyWeekly" &&
    dwRepeat === "specificDays" &&
    dwDays.size === 0;
  // Until a day has been picked, having none is not the user's mistake.
  const [daysTouched, setDaysTouched] = useState(false);
  // The preview's refusal can be of a value the user is still typing, so it only
  // describes its field. The submit's error speaks for a field that has both.
  // With no day picked, the preview refuses the missing days, not the time.
  const cadenceErrorProps =
    cadenceError !== null
      ? fieldErrorProps(cadenceErrorId)
      : previewError?.fields.includes("cadence") && !noDaysSelected
        ? { "aria-describedby": previewErrorId }
        : {};
  // An edited schedule's zone may be missing from TIMEZONES, a curated short
  // list: offer the stored value too, whatever is selected.
  const storedZone = existing?.timezone;
  const tzOptions =
    storedZone === undefined || TIMEZONES.includes(storedZone)
      ? TIMEZONES
      : [storedZone, ...TIMEZONES];

  // The marks are kept with the steps, so an edit or a removal of one leaves
  // them on the fields the error is about.
  const refuseWarnings = (
    message: string,
    refused: (step: WarningStepForm) => WarningStepForm["refused"],
  ) => {
    setWarnings((prev) =>
      prev.map((step) => ({ ...step, refused: refused(step) })),
    );
    setWarningError(message);
  };

  const clearErrors = () => {
    setNameError(null);
    setCadenceError(null);
    setTimezoneError(null);
    setCommandError(null);
    setWarningError(null);
    setRetentionError(null);
  };

  const buildCadence = (): {
    cron: string | null;
    interval_seconds: number | null;
  } => {
    if (cadenceMode === "cron") {
      return { cron: cron.trim(), interval_seconds: null };
    }
    if (cadenceMode === "dailyWeekly") {
      const h = Number(dwHour);
      const m = Number(dwMinute);
      const days =
        dwRepeat === "everyDay" ? null : [...dwDays].sort((a, b) => a - b);
      return {
        cron: composeDailyWeeklyCron(h, m, days),
        interval_seconds: null,
      };
    }
    const factor = intervalUnit === "hours" ? 3600 : 60;
    return {
      cron: null,
      interval_seconds: Math.round(Number(intervalValue) * factor),
    };
  };

  const warningSteps = () =>
    warnings.map((step) => ({
      offset_minutes: Number(step.offset),
      message: step.message,
    }));

  const fields = () => ({
    name,
    timezone,
    enabled,
    ...buildCadence(),
    command: action === "command" ? command : null,
    warning_steps: showWarnings ? warningSteps() : null,
    only_when_running: action === "backup" ? onlyWhenRunning : null,
  });
  // What the form held when it opened. An edit sends only what differs from it,
  // so it does not write an old value back over a change made since.
  const [opened] = useState(fields);
  const changedFields = (): UpdateScheduleRequest => {
    const before = new Map<string, unknown>(Object.entries(opened));
    return Object.fromEntries(
      Object.entries(fields()).filter(
        ([key, value]) =>
          JSON.stringify(value) !== JSON.stringify(before.get(key)),
      ),
    );
  };

  const onMutationError = (error: unknown) => {
    setAttempts((n) => n + 1);
    if (onForbidden(error)) {
      return;
    }
    if (!(error instanceof ApiError)) {
      showToast(t("schedules.error.generic"), "error");
      return;
    }
    switch (error.reason) {
      case "not_found":
        // The schedule being edited is gone, so no Save can succeed. A create's
        // 404 is the server's, which the generic toast covers.
        if (editing) {
          showToast(t("schedules.error.gone"), "error");
          queryClient.invalidateQueries({
            queryKey: schedulesKey(communityId, serverId),
          });
          return;
        }
        break;
      case "invalid_cron":
        setCadenceError(t("schedules.error.invalidCron"));
        return;
      case "invalid_cadence":
        setCadenceError(t("schedules.error.invalidCadence"));
        return;
      case "invalid_timezone":
        setTimezoneError(t("schedules.error.invalidTimezone"));
        return;
      case "invalid_schedule_name":
        setNameError(t("schedules.error.invalidName"));
        return;
      case "schedule_name_exists":
        setNameError(t("schedules.error.nameExists"));
        return;
      case "invalid_payload":
        if (showWarnings) {
          refuseWarnings(
            t("schedules.error.invalidWarnings"),
            apiRefusedWarnings(warnings),
          );
          return;
        }
        if (action === "command") {
          setCommandError(t("schedules.error.invalidCommand"));
          return;
        }
        // Neither payload field is rendered for this action (start/backup):
        // fall through to the generic toast rather than an invisible error.
        break;
      case "validation_error": {
        const fieldErrors = fieldErrorsFromValidation(error.body, [
          "name",
          "command",
        ]);
        if (fieldErrors?.name !== undefined) {
          setNameError(fieldErrors.name);
          return;
        }
        if (fieldErrors?.command !== undefined) {
          setCommandError(fieldErrors.command);
          return;
        }
        break;
      }
    }
    showToast(t("schedules.error.generic"), "error");
  };

  const save = useMutation({
    mutationFn: async (): Promise<{
      saved: ScheduleResponse;
      retention: "none" | "set" | "kept" | "failed";
    }> => {
      if (editing) {
        const saved = await api.patch(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}",
            {
              community_id: communityId,
              server_id: serverId,
              schedule_id: existing.id,
            },
          ),
          { body: JSON.stringify(changedFields()) },
        );
        return { saved, retention: "none" };
      }
      const body: CreateScheduleRequest = { action, ...fields() };
      const saved = await api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/schedules",
          { community_id: communityId, server_id: serverId },
        ),
        { body: JSON.stringify(body) },
      );
      if (!showRetention || retentionMode === "none") {
        return { saved, retention: "none" };
      }
      // The schedule exists now, so a failed retention write must not fail the
      // create: the dialog would stay open and a retry would refuse its own
      // name (409). It is reported on its own and the schedule is kept.
      try {
        // The policy shown came from the cached server, which the status frame
        // of one set from another session may not have reached yet: the PUT
        // sets the policy only while none is set, and a policy that now exists
        // is left in place.
        await api.put(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/backups/retention",
            { community_id: communityId, server_id: serverId },
          ),
          {
            body: JSON.stringify({ keep_last: keepLastN, only_if_unset: true }),
          },
        );
        return { saved, retention: "set" };
      } catch (error) {
        if (
          error instanceof ApiError &&
          error.reason === "retention_already_set"
        ) {
          return { saved, retention: "kept" };
        }
        // A 403 means the cached capabilities are stale (WEBUI_SPEC.md 7.3).
        onForbidden(error);
        return { saved, retention: "failed" };
      }
    },
    onSuccess: ({ saved, retention }) => {
      // "kept" sets none of the step's choice, so the toast says why.
      showToast(
        t(
          editing
            ? "schedules.updated"
            : retention === "kept"
              ? "schedules.createdRetentionKept"
              : "schedules.created",
        ),
        "success",
      );
      if (retention !== "none") {
        // The warning reads the policy from the server, so refetch it whatever
        // the outcome: a write reported as failed may still have landed (its
        // response lost), and "kept" found a policy the cache does not hold.
        queryClient.invalidateQueries({
          queryKey: serverKey(communityId, serverId),
        });
        queryClient.invalidateQueries({ queryKey: serversKey(communityId) });
        // The PUT starts a prune of the scheduled backups, which runs on after
        // it responds, so the backups table and stats strip refetch too, as
        // after the Backups tab's editor.
        queryClient.invalidateQueries({
          queryKey: backupsKey(communityId, serverId),
        });
        queryClient.invalidateQueries({
          queryKey: backupStatsKey(communityId, serverId),
        });
      }
      if (retention === "failed") {
        showToast(t("schedules.error.retentionNotSet"), "error");
      }
      onSaved(saved);
    },
    onError: onMutationError,
  });

  const submit = () => {
    clearErrors();
    setAttempts((n) => n + 1);
    // The API refuses a name that is blank once trimmed.
    if (sendName && trimAsApi(name) === "") {
      setNameError(t("common.fieldError.required"));
      return;
    }
    if (sendName && !nameFits(name)) {
      setNameError(t("common.nameTooLong", { max: MAX_NAME_LENGTH }));
      return;
    }
    // Client-side floor: the API rejects interval_seconds < 60 (as a generic
    // invalid_cadence), and the number input's min does not block a typed
    // fractional/zero value — catch it here with a specific message.
    if (cadenceMode === "interval") {
      const seconds = buildCadence().interval_seconds;
      if (seconds === null || !Number.isFinite(seconds) || seconds < 60) {
        setCadenceError(t("schedules.error.intervalTooShort"));
        return;
      }
      // The ceiling is the API's integer column (422 validation_error past it).
      if (seconds > MAX_INTERVAL_SECONDS) {
        setCadenceError(
          t("schedules.error.intervalTooLong", {
            max: Math.floor(MAX_INTERVAL_SECONDS / 3600),
          }),
        );
        return;
      }
    }
    // A blank Hour or Minute is no time: built into the cron, it would read as 0.
    if (
      cadenceMode === "dailyWeekly" &&
      (dwHour.trim() === "" || dwMinute.trim() === "")
    ) {
      setCadenceError(t("common.fieldError.required"));
      return;
    }
    // Both become console lines when the schedule runs, so the API holds them
    // to the console line's byte limit (422); name the limit here instead.
    if (
      action === "command" &&
      utf8ByteLength(command) > MAX_CONSOLE_LINE_BYTES
    ) {
      setCommandError(
        t("schedules.error.commandTooLong", { max: MAX_CONSOLE_LINE_BYTES }),
      );
      return;
    }
    if (
      showWarnings &&
      warnings.some(
        (step) => utf8ByteLength(step.message) > MAX_WARNING_MESSAGE_BYTES,
      )
    ) {
      refuseWarnings(
        t("schedules.error.warningTooLong", { max: MAX_WARNING_MESSAGE_BYTES }),
        (step) => ({
          offset: false,
          message: utf8ByteLength(step.message) > MAX_WARNING_MESSAGE_BYTES,
        }),
      );
      return;
    }
    // The API refuses an empty message, a fractional offset and one past its
    // int (1e21) with a structural 422 that names no field the dialog shows, so
    // the message must not be empty and the offset is held to the range the API
    // accepts.
    if (
      showWarnings &&
      warnings.some((step) => step.message === "" || !warningOffsetFits(step))
    ) {
      refuseWarnings(t("schedules.error.invalidWarnings"), (step) => ({
        offset: !warningOffsetFits(step),
        message: step.message === "",
      }));
      return;
    }
    if (showRetention && retentionMode === "keepLast" && keepLastN === null) {
      setRetentionError(
        t("backups.retention.error.keepLast", { max: MAX_RETENTION_COUNT }),
      );
      return;
    }
    // The callbacks of a `mutate` call do not run once this dialog has closed,
    // so an answer leaves the one opened since alone.
    save.mutate(undefined, {
      onSuccess: onClose,
      onError: (error) => {
        // A refusal no retry can get past.
        if (
          error instanceof ApiError &&
          (error.status === 403 || (editing && error.reason === "not_found"))
        ) {
          onClose();
        }
      },
    });
  };

  const addWarning = () =>
    setWarnings((prev) =>
      prev.length >= MAX_WARNING_STEPS
        ? prev
        : [...prev, { offset: "5", message: "" }],
    );
  const removeWarning = (index: number) =>
    setWarnings((prev) => prev.filter((_, i) => i !== index));
  const updateWarning = (index: number, patch: Partial<WarningStepForm>) =>
    setWarnings((prev) =>
      prev.map((step, i) => (i === index ? { ...step, ...patch } : step)),
    );

  return (
    <Modal
      open={true}
      title={t(
        editing ? "schedules.dialog.editTitle" : "schedules.dialog.createTitle",
      )}
      onClose={onClose}
      revealAlert={attempts}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={
              save.isPending ||
              noDaysSelected ||
              (confirmPrune && !pruneConfirmed)
            }
            onClick={submit}
          >
            {t(editing ? "schedules.dialog.save" : "schedules.dialog.create")}
          </button>
        </>
      }
    >
      <label className="field">
        {t("schedules.dialog.nameLabel")}
        <input
          type="text"
          aria-label={t("schedules.dialog.nameLabel")}
          aria-required
          {...fieldErrorProps(nameError !== null && nameErrorId)}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        {nameError !== null && (
          <FieldError id={nameErrorId}>{nameError}</FieldError>
        )}
      </label>

      <label className="field">
        {t("schedules.dialog.actionLabel")}
        {/* aria-label: a select wrapped in a label otherwise computes its
            accessible name from the label's text content INCLUDING its own
            option texts — an unusable name for AT and tests alike. */}
        <select
          value={action}
          disabled={editing}
          aria-label={t("schedules.dialog.actionLabel")}
          onChange={(e) => setAction(e.target.value as ScheduleAction)}
        >
          {(editing ? [action] : permittedActions).map((a) => (
            <option key={a} value={a}>
              {t(ACTION_LABEL[a])}
            </option>
          ))}
        </select>
      </label>
      {editing && <p className="sub">{t("schedules.dialog.actionLocked")}</p>}

      <div className="schedule-cadence">
        <label className="field">
          {t("schedules.dialog.cadenceLabel")}
          <select
            aria-label={t("schedules.dialog.cadenceLabel")}
            value={
              cadenceMode === "interval"
                ? "interval"
                : cadenceMode === "cron"
                  ? "cron"
                  : dwRepeat === "everyDay"
                    ? "daily"
                    : "weekly"
            }
            onChange={(e) => {
              const v = e.target.value;
              // The error is about the fields this choice replaces.
              setCadenceError(null);
              setDaysTouched(false);
              if (v === "interval") {
                setCadenceMode("interval");
              } else if (v === "daily") {
                setCadenceMode("dailyWeekly");
                setDwRepeat("everyDay");
              } else if (v === "weekly") {
                setCadenceMode("dailyWeekly");
                setDwRepeat("specificDays");
              } else {
                setCadenceMode("cron");
              }
            }}
          >
            <option value="interval">
              {t("schedules.dialog.cadence.interval")}
            </option>
            <option value="daily">{t("schedules.dialog.cadence.daily")}</option>
            <option value="weekly">
              {t("schedules.dialog.cadence.weekly")}
            </option>
            <option value="cron">{t("schedules.dialog.cadence.cron")}</option>
          </select>
        </label>

        {cadenceMode === "interval" && (
          <span className="schedule-interval-row">
            {t("schedules.dialog.intervalLabel")}
            <input
              type="number"
              min={1}
              aria-label={t("schedules.dialog.intervalLabel")}
              aria-required
              {...cadenceErrorProps}
              value={intervalValue}
              onChange={(e) => setIntervalValue(e.target.value)}
            />
            <select
              aria-label={t("schedules.dialog.intervalUnitLabel")}
              value={intervalUnit}
              onChange={(e) =>
                setIntervalUnit(e.target.value as "minutes" | "hours")
              }
            >
              <option value="minutes">
                {t("schedules.dialog.unit.minutes")}
              </option>
              <option value="hours">{t("schedules.dialog.unit.hours")}</option>
            </select>
          </span>
        )}

        {cadenceMode === "dailyWeekly" && dwRepeat === "specificDays" && (
          <>
            <div className="schedule-day-picker">
              {DAY_NUMBERS.map((d) => (
                <label key={d} className="checkbox">
                  <input
                    type="checkbox"
                    {...(daysTouched
                      ? fieldErrorProps(noDaysSelected && noDaysErrorId)
                      : noDaysSelected && {
                          "aria-describedby": noDaysErrorId,
                        })}
                    checked={dwDays.has(d)}
                    onChange={() => {
                      setDaysTouched(true);
                      setDwDays((prev) => {
                        const next = new Set(prev);
                        if (next.has(d)) next.delete(d);
                        else next.add(d);
                        return next;
                      });
                    }}
                  />
                  {t(DAY_LABELS[d])}
                </label>
              ))}
            </div>
            {noDaysSelected && (
              <FieldError id={noDaysErrorId} announce={daysTouched}>
                {t("schedules.dialog.noDaysSelected")}
              </FieldError>
            )}
          </>
        )}

        {cadenceMode === "dailyWeekly" && (
          <div className="schedule-time-row">
            <label>
              {t("schedules.dialog.hourLabel")}
              <input
                type="number"
                min={0}
                max={23}
                aria-label={t("schedules.dialog.hourLabel")}
                {...cadenceErrorProps}
                value={dwHour}
                onChange={(e) => setDwHour(e.target.value)}
              />
            </label>
            <span className="schedule-time-separator">:</span>
            <label>
              {t("schedules.dialog.minuteLabel")}
              <input
                type="number"
                min={0}
                max={59}
                aria-label={t("schedules.dialog.minuteLabel")}
                {...cadenceErrorProps}
                value={dwMinute}
                onChange={(e) => setDwMinute(e.target.value)}
              />
            </label>
          </div>
        )}

        {cadenceMode === "cron" && (
          <>
            <input
              type="text"
              aria-label={t("schedules.dialog.cronLabel")}
              aria-required
              {...cadenceErrorProps}
              placeholder={t("schedules.dialog.cronPlaceholder")}
              value={cron}
              onChange={(e) => setCron(e.target.value)}
            />
            <p className="schedule-cron-help">
              {t("schedules.dialog.cronHelp")}
            </p>
          </>
        )}

        {cadenceError !== null && (
          <FieldError id={cadenceErrorId}>{cadenceError}</FieldError>
        )}
      </div>

      <NextRunsPreview
        communityId={communityId}
        serverId={serverId}
        cadenceBody={JSON.stringify({
          ...buildCadence(),
          timezone,
          // An edit's interval preview is the schedule's own grid, jitter
          // included. A create has no id yet; undefined is omitted.
          schedule_id: existing?.id,
        })}
        timezone={timezone}
        approximate={cadenceMode === "interval" && !editing}
        error={previewError}
        errorId={previewErrorId}
        onError={setPreviewError}
      />

      <label className="field">
        {t("schedules.dialog.timezoneLabel")}
        {/* aria-label: see the action select — zone options would otherwise
            pollute the computed accessible name. */}
        <select
          value={timezone}
          aria-label={t("schedules.dialog.timezoneLabel")}
          {...(timezoneError !== null
            ? fieldErrorProps(timezoneErrorId)
            : previewError?.fields.includes("timezone") && {
                "aria-describedby": previewErrorId,
              })}
          onChange={(e) => setTimezone(e.target.value)}
        >
          {tzOptions.map((zone) => (
            <option key={zone} value={zone}>
              {zone}
            </option>
          ))}
        </select>
        {timezoneError !== null && (
          <FieldError id={timezoneErrorId}>{timezoneError}</FieldError>
        )}
      </label>

      {action === "command" && (
        <label className="field">
          {t("schedules.dialog.commandLabel")}
          <input
            type="text"
            aria-label={t("schedules.dialog.commandLabel")}
            aria-required
            {...fieldErrorProps(commandError !== null && commandErrorId)}
            placeholder={t("schedules.dialog.commandPlaceholder")}
            value={command}
            onChange={(e) => setCommand(e.target.value)}
          />
          {commandError !== null && (
            <FieldError id={commandErrorId}>{commandError}</FieldError>
          )}
        </label>
      )}

      {showWarnings && (
        <fieldset className="field schedules-warnings">
          <legend>{t("schedules.dialog.warningsLabel")}</legend>
          <p className="sub">{t("schedules.dialog.warningsHint")}</p>
          {warnings.map((step, index) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: rows are positional
            <div className="schedules-warning-row" key={index}>
              <input
                type="number"
                min={MIN_OFFSET_MINUTES}
                max={MAX_OFFSET_MINUTES}
                aria-label={t("schedules.dialog.warning.offset")}
                aria-required
                {...fieldErrorProps(
                  warningError !== null &&
                    step.refused?.offset &&
                    warningErrorId,
                )}
                value={step.offset}
                onChange={(e) =>
                  updateWarning(index, { offset: e.target.value })
                }
              />
              <input
                type="text"
                aria-label={t("schedules.dialog.warning.message")}
                aria-required
                {...fieldErrorProps(
                  warningError !== null &&
                    step.refused?.message &&
                    warningErrorId,
                )}
                value={step.message}
                onChange={(e) =>
                  updateWarning(index, { message: e.target.value })
                }
              />
              <button
                type="button"
                className="btn sm"
                onClick={() => removeWarning(index)}
              >
                {t("schedules.dialog.warning.remove")}
              </button>
            </div>
          ))}
          {warnings.length < MAX_WARNING_STEPS && (
            <button type="button" className="btn sm" onClick={addWarning}>
              {t("schedules.dialog.warning.add")}
            </button>
          )}
          {warningError !== null && (
            <FieldError id={warningErrorId}>{warningError}</FieldError>
          )}
        </fieldset>
      )}

      {action === "backup" && (
        <div className="field">
          <label className="checkbox">
            <input
              type="checkbox"
              checked={onlyWhenRunning}
              onChange={(e) => setOnlyWhenRunning(e.target.checked)}
            />
            {t("schedules.dialog.onlyWhenRunningLabel")}
          </label>
          <p className="sub">{t("schedules.dialog.onlyWhenRunningHint")}</p>
        </div>
      )}

      {showRetention && (
        <>
          <label className="field">
            {t("backups.retention.modeLabel")}
            {/* aria-label: see the action select. */}
            <select
              value={retentionMode}
              aria-label={t("backups.retention.modeLabel")}
              onChange={(e) => {
                setRetentionMode(e.target.value as "keepLast" | "none");
                setPruneConfirmedFor(null);
              }}
            >
              <option value="keepLast">
                {t("backups.retention.mode.keepLast")}
              </option>
              <option value="none">{t("backups.retention.mode.none")}</option>
            </select>
          </label>
          {retentionMode === "keepLast" && (
            <label className="field">
              {t("backups.retention.keepLastLabel")}
              <input
                type="number"
                min={1}
                max={MAX_RETENTION_COUNT}
                aria-label={t("backups.retention.keepLastLabel")}
                aria-required
                {...fieldErrorProps(
                  retentionError !== null && retentionErrorId,
                )}
                value={keepLast}
                onChange={(e) => {
                  setKeepLast(e.target.value);
                  setPruneConfirmedFor(null);
                }}
              />
              {retentionError !== null && (
                <FieldError id={retentionErrorId}>{retentionError}</FieldError>
              )}
            </label>
          )}
          <p className="sub">
            {t(
              retentionMode === "keepLast"
                ? "schedules.dialog.retentionKeepLastHint"
                : "schedules.dialog.retentionKeepAllHint",
            )}
          </p>
          {retentionMode === "keepLast" && (
            <p className="sub hint-secondary">
              {t("backups.retention.damagedAndUnknownHint")}
            </p>
          )}
          <div className={confirmPrune ? "field" : undefined}>
            {/* A live region, mounted while the step shows and empty while
                nothing is asked, so a line that changes once the step is up
                is a text change it announces: a count that arrives and
                unticks the box below, or a refetch that finds backups to
                delete and holds Create. A region inserted with its text is
                not reliably read out. */}
            <p
              id={pruneLineId}
              className="schedule-prune-warning"
              role="status"
            >
              {confirmPrune &&
                (pruneCount !== null
                  ? t("schedules.dialog.retentionPrune", { count: pruneCount })
                  : t(
                      // A read still in flight when backup:read is revoked
                      // is not counted, so the line does not say counting.
                      canReadBackups && backupsQuery.isFetching
                        ? "schedules.dialog.retentionPruneCounting"
                        : "schedules.dialog.retentionPruneUnknown",
                    ))}
            </p>
            {confirmPrune && (
              <label className="checkbox">
                <input
                  type="checkbox"
                  aria-describedby={pruneLineId}
                  checked={pruneConfirmed}
                  onChange={(e) =>
                    setPruneConfirmedFor(e.target.checked ? pruneKey : null)
                  }
                />
                {t("schedules.dialog.retentionPruneAck")}
              </label>
            )}
          </div>
        </>
      )}

      <label className="checkbox">
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => setEnabled(e.target.checked)}
        />
        {t("schedules.dialog.enabledLabel")}
      </label>
    </Modal>
  );
}

/** Read-only run-history view: outcome + sanitized detail + timestamps. */
function RunHistoryDialog({
  communityId,
  serverId,
  schedule,
  onClose,
}: {
  communityId: string;
  serverId: string;
  schedule: ScheduleResponse;
  onClose: () => void;
}) {
  const query = useQuery({
    queryKey: runsKey(communityId, serverId, schedule.id),
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}/runs",
          {
            community_id: communityId,
            server_id: serverId,
            schedule_id: schedule.id,
          },
        ),
        { signal },
      ),
  });

  return (
    <Modal
      open={true}
      title={t("schedules.runs.title", { name: schedule.name })}
      onClose={onClose}
      footer={
        <button type="button" className="btn" onClick={onClose}>
          {t("common.close")}
        </button>
      }
    >
      <RunHistoryBody
        pending={query.isPending}
        runs={query.data}
        errored={query.isError}
        timezone={schedule.timezone}
      />
    </Modal>
  );
}

function RunHistoryBody({
  pending,
  runs,
  errored,
  timezone,
}: {
  pending: boolean;
  runs: ScheduleRunResponse[] | undefined;
  errored: boolean;
  /** The schedule's IANA timezone, for formatting the run times. */
  timezone: string;
}) {
  if (pending) {
    return <p className="sub">{t("schedules.runs.loading")}</p>;
  }
  if (runs === undefined) {
    return (
      <p className="field-error">
        {errored ? t("schedules.runs.loadError") : t("schedules.runs.empty")}
      </p>
    );
  }
  if (runs.length === 0) {
    return <p className="sub">{t("schedules.runs.empty")}</p>;
  }
  return (
    <>
      <p className="sub">{t("schedules.timesIn", { zone: timezone })}</p>
      <table className="data schedules-runs">
        <thead>
          <tr>
            <th>{t("schedules.runs.col.outcome")}</th>
            <th>{t("schedules.runs.col.detail")}</th>
            <th>{t("schedules.runs.col.started")}</th>
            <th>{t("schedules.runs.col.finished")}</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => {
            const label = OUTCOME_LABEL[run.outcome];
            return (
              <tr key={run.id}>
                <td>
                  <span className={`badge run-${run.outcome}`}>
                    {label !== undefined ? t(label) : run.outcome}
                  </span>
                </td>
                <td>
                  {/* The host did not confirm the result: say what that means
                    rather than echo the bare category. */}
                  {run.outcome === "unknown"
                    ? t("schedules.runs.unknownDetail")
                    : (run.detail ?? t("schedules.none"))}
                </td>
                <td>{formatInTimezone(run.started_at, timezone)}</td>
                <td>{formatInTimezone(run.finished_at, timezone)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </>
  );
}

/** Split an interval in seconds into a form value + unit (hours if clean). */
function intervalToForm(seconds: number): {
  value: string;
  unit: "minutes" | "hours";
} {
  if (seconds % 3600 === 0) {
    return { value: String(seconds / 3600), unit: "hours" };
  }
  return { value: String(seconds / 60), unit: "minutes" };
}

/**
 * Format an ISO datetime in the given IANA timezone (the schedule's zone),
 * with the zone's short name in the viewer's locale ("EST", "EDT", "GMT+9"),
 * so the two passes of an hour a DST change repeats read apart. The name is
 * kept on one line, as a browser may break "GMT-5" after its minus sign.
 */
function formatInTimezone(iso: string, tz: string): ReactNode {
  const options: Intl.DateTimeFormatOptions = {
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
    second: "numeric",
    timeZoneName: "short",
  };
  let format: Intl.DateTimeFormat;
  try {
    format = new Intl.DateTimeFormat(undefined, { ...options, timeZone: tz });
  } catch {
    // Invalid zone (shouldn't happen, but fall back to browser-local).
    format = new Intl.DateTimeFormat(undefined, options);
  }
  const date = new Date(iso);
  // format() is the text toLocaleString gives; formatToParts only finds the
  // name in it, as its parts keep a narrow no-break space before AM/PM.
  const text = format.format(date);
  const zone =
    format.formatToParts(date).find((part) => part.type === "timeZoneName")
      ?.value ?? "";
  const at = text.lastIndexOf(zone);
  return (
    <>
      {text.slice(0, at)}
      <span className="zone-name">{zone}</span>
      {text.slice(at + zone.length)}
    </>
  );
}

type PreviewError = FormError<"cadence" | "timezone">;

/**
 * Preview of a cadence's next occurrences (5 of them) from the preview endpoint.
 *
 * Fetches at once on mount, then on each cadence/timezone change with a 500ms
 * debounce. Shows validation errors inline.
 */
function NextRunsPreview({
  communityId,
  serverId,
  cadenceBody,
  timezone,
  approximate,
  error,
  errorId,
  onError,
}: {
  communityId: string;
  serverId: string;
  /** Pre-serialized JSON body for the preview request. Changes trigger a
   *  debounced re-fetch. */
  cadenceBody: string;
  /** The schedule's IANA timezone, for formatting the preview datetimes. */
  timezone: string;
  /** Whether the list is approximate (shows the caption): an interval
   *  cadence with no schedule id to seed its jitter, as on create. */
  approximate: boolean;
  /** The preview's refusal, held by the dialog, whose fields it is about. */
  error: PreviewError | null;
  errorId: string;
  onError: (error: PreviewError | null) => void;
}) {
  const [runs, setRuns] = useState<string[] | null>(null);
  const [loading, setLoading] = useState(true);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const mountRef = useRef(true);

  useEffect(() => {
    const controller = new AbortController();
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
    }

    const doFetch = () => {
      setLoading(true);
      onError(null);
      api
        .post(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/schedules/preview",
            { community_id: communityId, server_id: serverId },
          ),
          {
            body: cadenceBody,
            signal: controller.signal,
          },
        )
        .then((data) => {
          setRuns((data as { next_runs: string[] }).next_runs);
          setLoading(false);
        })
        .catch((err: unknown) => {
          if (err instanceof DOMException && err.name === "AbortError") return;
          setLoading(false);
          if (err instanceof ApiError) {
            switch (err.reason) {
              case "invalid_cron":
                onError({
                  message: t("schedules.error.invalidCron"),
                  fields: ["cadence"],
                });
                return;
              case "invalid_cadence":
                onError({
                  message: t("schedules.error.invalidCadence"),
                  fields: ["cadence"],
                });
                return;
              case "invalid_timezone":
                onError({
                  message: t("schedules.error.invalidTimezone"),
                  fields: ["timezone"],
                });
                return;
            }
          }
          setRuns(null);
        });
    };

    if (mountRef.current) {
      mountRef.current = false;
      doFetch();
    } else {
      timerRef.current = setTimeout(doFetch, 500);
    }

    return () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
      }
      controller.abort();
    };
  }, [communityId, serverId, cadenceBody, onError]);

  return (
    <div className="schedule-preview" data-testid="next-runs-preview">
      <strong>{t("schedules.dialog.nextRuns")}</strong>
      {loading && (
        <p className="sub">{t("schedules.dialog.nextRunsLoading")}</p>
      )}
      {error !== null && (
        <FieldError id={errorId} announce={false}>
          {error.message}
        </FieldError>
      )}
      {runs !== null && !loading && error === null && (
        <>
          <p className="sub">{t("schedules.timesIn", { zone: timezone })}</p>
          <ul className="schedule-preview-list">
            {runs.map((run) => (
              <li key={run}>{formatInTimezone(run, timezone)}</li>
            ))}
          </ul>
          {approximate && (
            <p className="schedule-preview-approx">
              {t("schedules.dialog.nextRunsApproximate")}
            </p>
          )}
        </>
      )}
    </div>
  );
}
