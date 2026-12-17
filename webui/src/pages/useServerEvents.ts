/**
 * Live per-server events for the detail page (WEBUI_SPEC.md 6.4, 6.5, 7.2).
 *
 * Wires the framework-free {@link ServerEventsClient} into the detail page as
 * ONE socket shared by all tabs: it subscribes to status + log + metrics once,
 * accumulates a bounded log buffer in an external store (see Performance below)
 * and a windowed metrics buffer in React state, and patches the server-detail
 * query cache on each status frame so the header pill updates live without a
 * refetch. A `gap` frame is appended to the log
 * buffer as a marker so log views can render an inline "missed events" divider;
 * the hook appends the same marker itself when an open socket drops, because
 * lines emitted while it is down are never replayed (#1726).
 *
 * Degraded handling follows SPEC 7.2: on socket loss the client reconnects with
 * backoff and the hook refetches the detail query once (status-only REST
 * fallback) and reports `degraded` for the banner; there is NO log/metrics
 * polling fallback — those streams resume when the socket reopens. The API
 * replays no missed frames, but it opens every connection — and follows every
 * gap frame that dropped status — with a status snapshot, which patches the
 * header pill the same way a status frame does (#1795); every reconnect and
 * every gap frame also still refetches the detail query once as a
 * belt-and-suspenders reconcile (#1723). A live state outlives the detail query's REST reads (#3213): one
 * received before the query has loaded, or while a read is in flight, is
 * re-applied when the response lands unless that read's request started
 * after it ({@link observeRestResponses}), so an older response never rolls
 * the pill back.
 *
 * The client is recreated per (community, server) pair and torn down on unmount
 * / navigation, so a stale page's socket never patches another server's cache.
 *
 * Performance: the log buffer is managed as an external store (via
 * {@link LogStore}) so that appending a line does NOT trigger a React state
 * update in the parent component. Only tabs that subscribe via
 * {@link useLogs} re-render on log changes, keeping unrelated tabs (files,
 * settings, etc.) free from per-line re-renders (#1725).  Each entry carries
 * a pre-stripped `stripped` field so `stripMinecraftCodes` runs once at append
 * time rather than per entry per render frame.
 */

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import type { components } from "../api/schema";
import { stripMinecraftCodes } from "./mcFormat.ts";
import { observeRestResponses, stamp } from "./restReads.ts";
import {
  type Crash,
  type RetentionPolicy,
  ServerEventsClient,
  type ServerFrame,
  type SnapshotFailure,
  type WorkingSetCondition,
} from "./serverEvents.ts";
import { serverKey } from "./serverKey.ts";
import {
  atRest,
  NOT_RESTARTED_CRASH_REASONS,
  normalizeState,
} from "./serverState.ts";

type ServerResponse = components["schemas"]["ServerResponse"];

/**
 * A log buffer entry: a parsed line, a gap divider, or a local RCON echo.
 *
 * Entries with a `line` also carry a `stripped` field — the line with
 * Minecraft §-formatting codes removed — computed once at append time so
 * render paths never need to call `stripMinecraftCodes` themselves (#1725).
 */
export type LogEntry =
  | {
      id: number;
      kind: "line";
      line: string;
      stripped: string;
      stream: "stdout" | "stderr";
    }
  | { id: number; kind: "gap" }
  // A locally-echoed RCON command and its output (WEBUI_SPEC.md 6.5).
  | { id: number; kind: "command"; line: string; stripped: string }
  | { id: number; kind: "output"; line: string; stripped: string };

/** A windowed metrics sample for the sparklines. */
export interface MetricsSample {
  cpuMillis: number;
  memoryBytes: number;
  playerCount: number;
  /** The online players' names, `null` when not known (`MetricsFrame`). */
  playerNames: string[] | null;
}

/** A local RCON echo to append into the stream (command + its output). */
export type LocalEcho = { kind: "command" | "output"; line: string };

// ── Log store (external store for useSyncExternalStore) ────────────────────

/**
 * Caps. The full log buffer is bounded so a long-lived page does not grow
 * without limit; the Overview tail shows the last {@link TAIL_LINES} of it. The
 * metrics window is the last N samples kept client-side only (no persistence,
 * SPEC Section 8 / 6.4).
 */
const LOG_BUFFER_MAX = 2000;
export const TAIL_LINES = 200;
export const METRICS_WINDOW = 60;

/** Keep only the most recent {@link LOG_BUFFER_MAX} log entries. */
function trim(entries: LogEntry[]): LogEntry[] {
  return entries.length > LOG_BUFFER_MAX
    ? entries.slice(-LOG_BUFFER_MAX)
    : entries;
}

/**
 * An external store for the log buffer, designed for {@link useSyncExternalStore}.
 * Mutations notify subscribers without touching React state in the parent,
 * so only components that call {@link useLogs} re-render on log changes.
 */
export interface LogStore {
  subscribe: (listener: () => void) => () => void;
  getSnapshot: () => LogEntry[];
  appendLine: (line: string, stream: "stdout" | "stderr") => void;
  appendGap: () => void;
  appendLocal: (items: LocalEcho[]) => void;
  clear: () => void;
}

function createLogStore(): LogStore {
  let entries: LogEntry[] = [];
  let nextId = 0;
  const listeners = new Set<() => void>();

  function notify() {
    for (const fn of listeners) fn();
  }

  return {
    subscribe(fn: () => void) {
      listeners.add(fn);
      return () => {
        listeners.delete(fn);
      };
    },
    getSnapshot() {
      return entries;
    },
    appendLine(line: string, stream: "stdout" | "stderr") {
      entries = trim([
        ...entries,
        {
          id: nextId++,
          kind: "line" as const,
          line,
          stripped: stripMinecraftCodes(line),
          stream,
        },
      ]);
      notify();
    },
    appendGap() {
      entries = trim([...entries, { id: nextId++, kind: "gap" as const }]);
      notify();
    },
    appendLocal(items: LocalEcho[]) {
      entries = trim([
        ...entries,
        ...items.map((e) => ({
          id: nextId++,
          ...e,
          stripped: stripMinecraftCodes(e.line),
        })),
      ]);
      notify();
    },
    clear() {
      entries = [];
      notify();
    },
  };
}

/**
 * Subscribe to the log store and return the current entries array.
 * Only components that call this hook re-render on log changes (#1725).
 */
export function useLogs(store: LogStore): LogEntry[] {
  return useSyncExternalStore(store.subscribe, store.getSnapshot);
}

// ── Hook ───────────────────────────────────────────────────────────────────

/** The live view a detail page exposes to its tabs. */
export interface ServerEventsState {
  logStore: LogStore;
  metrics: MetricsSample[];
  degraded: boolean;
  /**
   * The detail string from the latest status frame. A crash's detail is also
   * stored with the server (#3281) and patched into the detail query as
   * `crash_detail`; this is the live one, for the states whose detail is not.
   */
  statusDetail: string;
  /** Append locally-echoed RCON lines (command + output) into the stream. */
  appendLocal: (entries: LocalEcho[]) => void;
}

/**
 * Subscribe to the server events stream for `(communityId, serverId)`. Returns
 * the live log store, metrics buffer, the degraded flag and a local-echo
 * appender.
 */
export function useServerEvents(
  communityId: string,
  serverId: string,
): ServerEventsState {
  const queryClient = useQueryClient();
  // The log buffer lives in an external store (created once, never replaced)
  // so appending a line does NOT trigger a state update in this component —
  // only subscribers via useLogs re-render (#1725).
  const [logStore] = useState(createLogStore);
  const [metrics, setMetrics] = useState<MetricsSample[]>([]);
  const [degraded, setDegraded] = useState(false);
  const [statusDetail, setStatusDetail] = useState("");

  const appendLocal = useCallback(
    (entries: LocalEcho[]) => {
      logStore.appendLocal(entries);
    },
    [logStore],
  );

  useEffect(() => {
    logStore.clear();
    setMetrics([]);
    setDegraded(false);
    setStatusDetail("");
    const key = serverKey(communityId, serverId);

    // The live observed and desired states, assignment, final-snapshot
    // refusal, failed final snapshot, working-set condition, backup retention
    // policy, whether the creation has yet to finish, whether a backup
    // schedule is enabled, the Worker that holds the working set torn, last
    // crash and whether the reconciler leaves it alone, not yet superseded by
    // a REST read, each stamped with when it was received (#3213). They are
    // stamped apart, as different frames carry them (#3428, #3818, #4054,
    // #3977, #900, #4169, #4068, #4167, #3204, #3281).
    let observed: { value: string; at: number } | null = null;
    let desired: { value: string; at: number } | null = null;
    let assigned: { value: string | null; at: number } | null = null;
    let refusal: { value: string | null; at: number } | null = null;
    let failure: { value: SnapshotFailure; at: number } | null = null;
    let condition: { value: WorkingSetCondition | null; at: number } | null =
      null;
    let retention: { value: RetentionPolicy | null; at: number } | null = null;
    let unfinished: { value: boolean; at: number } | null = null;
    let backingUp: { value: boolean; at: number } | null = null;
    let torn: { value: string | null; at: number } | null = null;
    let crash: { value: Crash; at: number } | null = null;
    let notRestarted: { value: boolean; at: number } | null = null;

    // Patch `fields` into the detail query so the header pill and controls
    // update live (no refetch). A frame patches only the field it carries, so
    // an intent frame never rewrites the optimistic transition
    // `useLifecycleMutation` put in the cache (#3428); a REST response gets
    // every live state written back over it.
    const patch = (
      fields: Partial<
        Pick<
          ServerResponse,
          | "observed_state"
          | "desired_state"
          | "assigned_worker_id"
          | "final_snapshot_refusal"
          | "final_snapshot_failure"
          | "final_snapshot_failed_worker_id"
          | "working_set_condition"
          | "backup_retention"
          | "creation_incomplete"
          | "has_enabled_backup_schedule"
          | "working_set_torn_worker_id"
          | "crash_reason"
          | "crash_detail"
          | "crash_not_restarted"
        >
      >,
    ) => {
      if (Object.keys(fields).length === 0) {
        return;
      }
      queryClient.setQueryData<ServerResponse>(key, (current) =>
        current === undefined ? current : { ...current, ...fields },
      );
    };

    const refetch = () => {
      queryClient.invalidateQueries({ queryKey: key });
    };

    // Whether the metrics window holds a sample. A REST read that finds the
    // server at rest drops them only then: with none, it sets no state.
    let sampled = false;

    const unobserve = observeRestResponses(
      queryClient,
      key,
      (readStartedAt) => {
        if (observed !== null && observed.at < readStartedAt) {
          observed = null;
        }
        if (desired !== null && desired.at < readStartedAt) {
          desired = null;
        }
        if (assigned !== null && assigned.at < readStartedAt) {
          assigned = null;
        }
        if (refusal !== null && refusal.at < readStartedAt) {
          refusal = null;
        }
        if (failure !== null && failure.at < readStartedAt) {
          failure = null;
        }
        if (condition !== null && condition.at < readStartedAt) {
          condition = null;
        }
        if (retention !== null && retention.at < readStartedAt) {
          retention = null;
        }
        if (unfinished !== null && unfinished.at < readStartedAt) {
          unfinished = null;
        }
        if (backingUp !== null && backingUp.at < readStartedAt) {
          backingUp = null;
        }
        if (torn !== null && torn.at < readStartedAt) {
          torn = null;
        }
        if (crash !== null && crash.at < readStartedAt) {
          crash = null;
        }
        if (notRestarted !== null && notRestarted.at < readStartedAt) {
          notRestarted = null;
        }
        patch({
          ...(observed !== null && { observed_state: observed.value }),
          ...(desired !== null && { desired_state: desired.value }),
          ...(assigned !== null && { assigned_worker_id: assigned.value }),
          ...(refusal !== null && { final_snapshot_refusal: refusal.value }),
          ...(failure !== null && snapshotFailureFields(failure.value)),
          ...(condition !== null && {
            working_set_condition: condition.value,
          }),
          ...(retention !== null && { backup_retention: retention.value }),
          ...(unfinished !== null && {
            creation_incomplete: unfinished.value,
          }),
          ...(backingUp !== null && {
            has_enabled_backup_schedule: backingUp.value,
          }),
          ...(torn !== null && { working_set_torn_worker_id: torn.value }),
          ...(crash !== null && crashFields(crash.value)),
          ...(notRestarted !== null && {
            crash_not_restarted: notRestarted.value,
          }),
        });
        // With the socket down, a read is the only way the page learns that
        // the server is at rest (#5079), so it drops the samples as a status
        // frame does. The state is the one the page now shows: the read's,
        // or a newer frame's.
        const current = queryClient.getQueryData<ServerResponse>(key);
        if (
          sampled &&
          current !== undefined &&
          atRest(normalizeState(current.observed_state))
        ) {
          sampled = false;
          setMetrics([]);
        }
      },
    );

    const applyDesired = (state: string) => {
      desired = { value: state, at: stamp() };
      patch({ desired_state: state });
    };

    // A placement or a release (#3818): the Worker badge and the lifecycle
    // controls follow the assignment, so it is patched like the states.
    const applyAssigned = (workerId: string | null) => {
      assigned = { value: workerId, at: stamp() };
      patch({ assigned_worker_id: workerId });
    };

    // Why the Worker a stop still holds refused its final snapshot, or `null`
    // once it is released (#4054): the held notice and the release without
    // the snapshot follow it (#4057).
    const applyRefusal = (value: string | null) => {
      refusal = { value, at: stamp() };
      patch({ final_snapshot_refusal: value });
    };

    // The failed final snapshot of the last stop, or none once it is cleared
    // (#3977): the header's notice follows it.
    const applyFailure = (value: SnapshotFailure) => {
      failure = { value, at: stamp() };
      patch(snapshotFailureFields(value));
    };

    // The snapshot publish refused for the working set, or `null` once a
    // publish commits (#900): the header's notice follows it.
    const applyCondition = (value: WorkingSetCondition | null) => {
      condition = { value, at: stamp() };
      patch({ working_set_condition: value });
    };

    // The backup retention policy, `null` once cleared (#4169): the Backups
    // tab's editor and the keep-all warning follow it.
    const applyRetention = (value: RetentionPolicy | null) => {
      retention = { value, at: stamp() };
      patch({ backup_retention: value });
    };

    // Whether the server's creation has yet to finish (#4068): the header's
    // notice and Start's hold follow it.
    const applyUnfinished = (value: boolean) => {
      unfinished = { value, at: stamp() };
      patch({ creation_incomplete: value });
    };

    // Whether the server has an enabled backup schedule (#4167): the keep-all
    // warning follows it.
    const applyBackingUp = (value: boolean) => {
      backingUp = { value, at: stamp() };
      patch({ has_enabled_backup_schedule: value });
    };

    // The Worker that holds the working set torn, `null` once a platform
    // admin clears it (#3204): the header's notice follows it.
    const applyTorn = (value: string | null) => {
      torn = { value, at: stamp() };
      patch({ working_set_torn_worker_id: value });
    };

    // The last crash (#3281), which the crash banner explains: a crashed
    // status frame carries it as its detail and reason, and a snapshot as the
    // stored fields.
    const applyCrash = (value: Crash) => {
      crash = { value, at: stamp() };
      patch(crashFields(value));
    };

    // Whether the reconciler leaves the crash alone (#3281): the API's rule,
    // a crash newer than the row's last intent commit or edit (a narrow write,
    // such as a backup-retention change, does not count) with a reason that
    // recurs, whose running-intent term `crashNotRestarted` checks. A crashed frame is
    // the newest thing about the row, so its reason decides; an intent frame
    // is a newer write, which clears it.
    const applyNotRestarted = (value: boolean) => {
      notRestarted = { value, at: stamp() };
      patch({ crash_not_restarted: value });
    };

    const applyState = (state: string) => {
      observed = { value: state, at: stamp() };
      patch({ observed_state: state });
      // Once the server settles at rest there is no metrics stream (SPEC
      // 7.2); drop the windowed samples so the strip falls back to the idle
      // copy instead of freezing the last numbers forever.
      if (atRest(normalizeState(state))) {
        sampled = false;
        setMetrics([]);
      }
    };

    // The state whose live transition carried the current status detail. A
    // snapshot carries no live detail (only a crash's is stored, #3281), so it
    // keeps the detail only while it still reports that same state (#1795).
    let detailState: string | null = null;

    const onFrame = (frame: ServerFrame) => {
      if (frame.kind === "status") {
        // A change of the server's intent (#3428) says nothing about its
        // observed state, so the crash detail stands.
        if (frame.desiredState !== undefined) {
          applyDesired(frame.desiredState);
          applyNotRestarted(false);
        }
        if (frame.assignedWorkerId !== undefined) {
          applyAssigned(frame.assignedWorkerId);
        }
        if (frame.finalSnapshotRefusal !== undefined) {
          applyRefusal(frame.finalSnapshotRefusal);
        }
        if (frame.snapshotFailure !== undefined) {
          applyFailure(frame.snapshotFailure);
        }
        if (frame.workingSetCondition !== undefined) {
          applyCondition(frame.workingSetCondition);
        }
        if (frame.backupRetention !== undefined) {
          applyRetention(frame.backupRetention);
        }
        if (frame.creationIncomplete !== undefined) {
          applyUnfinished(frame.creationIncomplete);
        }
        if (frame.hasEnabledBackupSchedule !== undefined) {
          applyBackingUp(frame.hasEnabledBackupSchedule);
        }
        if (frame.tornWorkerId !== undefined) {
          applyTorn(frame.tornWorkerId);
        }
        if (frame.state !== undefined) {
          applyState(frame.state);
          // The API stores this report's reason and detail as the last
          // crash, "" as none (#3281).
          if (frame.state === "crashed") {
            applyCrash({
              reason: frame.reason === "" ? null : frame.reason,
              detail: frame.detail === "" ? null : frame.detail,
            });
            applyNotRestarted(NOT_RESTARTED_CRASH_REASONS.has(frame.reason));
          }
          setStatusDetail(frame.detail);
          detailState = frame.state;
        }
        return;
      }
      if (frame.kind === "snapshot") {
        if (frame.desiredState !== undefined) {
          applyDesired(frame.desiredState);
        }
        if (frame.assignedWorkerId !== undefined) {
          applyAssigned(frame.assignedWorkerId);
        }
        if (frame.finalSnapshotRefusal !== undefined) {
          applyRefusal(frame.finalSnapshotRefusal);
        }
        if (frame.snapshotFailure !== undefined) {
          applyFailure(frame.snapshotFailure);
        }
        if (frame.workingSetCondition !== undefined) {
          applyCondition(frame.workingSetCondition);
        }
        if (frame.backupRetention !== undefined) {
          applyRetention(frame.backupRetention);
        }
        if (frame.creationIncomplete !== undefined) {
          applyUnfinished(frame.creationIncomplete);
        }
        if (frame.hasEnabledBackupSchedule !== undefined) {
          applyBackingUp(frame.hasEnabledBackupSchedule);
        }
        if (frame.tornWorkerId !== undefined) {
          applyTorn(frame.tornWorkerId);
        }
        applyState(frame.state);
        if (frame.crash !== undefined) {
          applyCrash(frame.crash);
        }
        if (frame.crashNotRestarted !== undefined) {
          applyNotRestarted(frame.crashNotRestarted);
        }
        if (frame.state !== detailState) {
          setStatusDetail("");
          detailState = frame.state;
        }
        return;
      }
      if (frame.kind === "metrics") {
        sampled = true;
        setMetrics((prev) =>
          [
            ...prev,
            {
              cpuMillis: frame.cpuMillis,
              memoryBytes: frame.memoryBytes,
              playerCount: frame.playerCount,
              playerNames: frame.playerNames,
            },
          ].slice(-METRICS_WINDOW),
        );
        return;
      }
      if (frame.kind === "log") {
        logStore.appendLine(frame.line, frame.stream);
        return;
      }
      // gap: the stream dropped frames (slow-client overflow). Mark the log
      // buffer and refetch the detail query once — a dropped status frame is
      // never replayed (#1723).
      logStore.appendGap();
      refetch();
    };

    // Lines emitted between a drop and the reconnect are lost for good (the
    // API replays nothing on subscribe), so mark the drop point with the same
    // gap marker. `wasOpen` gates it: no marker before the first open, and the
    // failed reconnect attempts that follow a drop (each fires onDown again)
    // do not stack markers.
    let wasOpen = false;
    // Resync gate (#1723): true only until the socket's first connect outcome.
    // Any later open — drop→reopen, an open after failed initial connects, or
    // a rotation reconnect (which `wasOpen` never sees: rotation tears down
    // without onDown) — follows a window in which status frames may have been
    // dropped, so it must refetch the detail query once. The pristine first
    // open needs no refetch: the mount fetch covers it.
    let pristine = true;

    const client = new ServerEventsClient(communityId, serverId, {
      onFrame,
      onOpen: () => {
        if (!pristine) {
          // The onDown fallback refetched at drop time; transitions between
          // that refetch and this reopen were lost for good, reconcile once.
          refetch();
        }
        pristine = false;
        wasOpen = true;
        setDegraded(false);
      },
      onDown: () => {
        pristine = false;
        if (wasOpen) {
          wasOpen = false;
          logStore.appendGap();
        }
        setDegraded(true);
        // Status-only REST fallback: one refetch picks up the latest observed
        // state while the socket is down (no log/metrics polling, SPEC 7.2).
        refetch();
      },
      onAccessLost: () => {
        // The user lost read access to this server, or it is gone, and the
        // socket stopped for good (#3313). Reset the detail query so the page
        // shows its own load-error state: a failed refetch alone would keep
        // the cached server on screen.
        queryClient.resetQueries({ queryKey: key });
      },
    });
    client.start();

    return () => {
      client.close();
      unobserve();
    };
  }, [communityId, serverId, queryClient, logStore]);

  return {
    logStore,
    metrics,
    degraded,
    statusDetail,
    appendLocal,
  };
}

/** A {@link Crash} as the detail query's fields. */
function crashFields(
  value: Crash,
): Pick<ServerResponse, "crash_reason" | "crash_detail"> {
  return { crash_reason: value.reason, crash_detail: value.detail };
}

/** A {@link SnapshotFailure} as the detail query's fields. */
function snapshotFailureFields(
  value: SnapshotFailure,
): Pick<
  ServerResponse,
  "final_snapshot_failure" | "final_snapshot_failed_worker_id"
> {
  return {
    final_snapshot_failure: value.reason,
    final_snapshot_failed_worker_id: value.workerId,
  };
}
