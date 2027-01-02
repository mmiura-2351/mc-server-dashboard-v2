/**
 * Live per-server events for the detail page (WEBUI_SPEC.md 6.4, 6.5, 7.2).
 *
 * Wires the framework-free {@link ServerEventsClient} into the detail page as
 * ONE socket shared by all tabs: it subscribes to status + log + metrics once,
 * accumulates a bounded log buffer in an external store ({@link LogStore}) and
 * a windowed metrics buffer in React state, and patches the server-detail query
 * cache on each status frame so the header pill updates live without a refetch.
 * A `gap` frame is appended to the log buffer as a marker so log views can
 * render an inline "missed events" divider; the hook appends the same marker
 * itself when an open socket drops, because lines emitted while it is down are
 * never replayed.
 *
 * On socket loss the client reconnects with backoff, and the hook reports
 * `degraded` for the banner and refetches the detail query at the drop and
 * after every failed reconnect attempt. There is no
 * log/metrics polling: those streams resume when the socket reopens. The API
 * replays no missed frames, but it opens every connection, and follows every
 * gap frame that dropped status, with a status snapshot, which patches the
 * header pill the same way a status frame does. Every reconnect and every gap
 * frame also refetches the detail query once.
 *
 * A live state outlives the detail query's REST reads: one received before the
 * query has loaded, or while a read is in flight, is re-applied when the
 * response lands unless that read's request started after it
 * ({@link observeRestResponses}), so an older response never rolls the pill
 * back.
 *
 * The client is recreated per (community, server) pair and torn down on unmount
 * / navigation, so a stale page's socket never patches another server's cache.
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
 * A log buffer entry: a parsed line, a gap divider, or a local RCON echo. An
 * entry with a `line` also carries it as `stripped`, without Minecraft's
 * §-formatting codes, computed once at append time rather than per render.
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

/**
 * The full log buffer is bounded so a long-lived page does not grow without
 * limit; the Overview tail shows the last {@link TAIL_LINES} of it. The metrics
 * window is the last N samples, kept client-side only.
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
 * An external store for the log buffer, for {@link useSyncExternalStore}.
 * Appending a line sets no React state in the parent, so only components that
 * call {@link useLogs} re-render on log changes, not every tab. Appends are
 * published once per animation frame, in the order they were made, so a burst
 * of frames builds one buffer and renders once rather than once per line.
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
  // The entries appended since the last publish.
  let pending: LogEntry[] = [];
  let frame: number | null = null;
  let nextId = 0;
  const listeners = new Set<() => void>();

  function notify() {
    for (const fn of listeners) fn();
  }

  function publish() {
    frame = null;
    entries = trim([...entries, ...pending]);
    pending = [];
    notify();
  }

  function append(entry: LogEntry) {
    pending.push(entry);
    // A hidden tab runs no animation frame, so the queue keeps only what the
    // buffer can hold, dropping the oldest at twice that rather than per line.
    if (pending.length >= 2 * LOG_BUFFER_MAX) {
      pending = pending.slice(-LOG_BUFFER_MAX);
    }
    frame ??= requestAnimationFrame(publish);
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
      append({
        id: nextId++,
        kind: "line",
        line,
        stripped: stripMinecraftCodes(line),
        stream,
      });
    },
    appendGap() {
      append({ id: nextId++, kind: "gap" });
    },
    appendLocal(items: LocalEcho[]) {
      for (const e of items) {
        append({ id: nextId++, ...e, stripped: stripMinecraftCodes(e.line) });
      }
    },
    clear() {
      if (frame !== null) {
        cancelAnimationFrame(frame);
        frame = null;
      }
      pending = [];
      entries = [];
      notify();
    },
  };
}

/**
 * Subscribe to the log store and return the current entries array. Only
 * components that call this hook re-render on log changes.
 */
export function useLogs(store: LogStore): LogEntry[] {
  return useSyncExternalStore(store.subscribe, store.getSnapshot);
}

/** The live view a detail page exposes to its tabs. */
export interface ServerEventsState {
  logStore: LogStore;
  metrics: MetricsSample[];
  degraded: boolean;
  /**
   * The detail string from the latest status frame. A crash's detail is also
   * stored with the server and patched into the detail query as `crash_detail`;
   * this is the live one, for the states whose detail is not.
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

    // The live fields, each stamped with when it was received, until a REST
    // read supersedes it. They are stamped apart, as different frames carry
    // them. `notRestarted` is whether the reconciler leaves the last crash
    // alone.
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
    // update live. A frame patches only the fields it carries, so an intent
    // frame never rewrites the optimistic transition `useLifecycleMutation` put
    // in the cache; a REST response gets every live state written back over it.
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

    // The user lost read access to this server, or it is gone, and the socket
    // stopped. It stays so until a read of the server succeeds, which says that
    // they have access again.
    let accessLost = false;

    const unobserve = observeRestResponses(
      queryClient,
      key,
      (readStartedAt) => {
        if (accessLost) {
          accessLost = false;
          client = connect();
        }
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
        // With the socket down, a read is the only way the page learns that the
        // server is at rest, so it drops the samples as a status frame does.
        // The state is the one the page now shows: the read's, or a newer
        // frame's.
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

    // A placement or a release: the Worker badge and the lifecycle controls
    // follow the assignment, so it is patched like the states.
    const applyAssigned = (workerId: string | null) => {
      assigned = { value: workerId, at: stamp() };
      patch({ assigned_worker_id: workerId });
    };

    // Why the Worker a stop still holds refused its final snapshot, or `null`
    // once it is released: the held notice and the release without the snapshot
    // follow it.
    const applyRefusal = (value: string | null) => {
      refusal = { value, at: stamp() };
      patch({ final_snapshot_refusal: value });
    };

    // The failed final snapshot of the last stop, or none once it is cleared:
    // the header's notice follows it.
    const applyFailure = (value: SnapshotFailure) => {
      failure = { value, at: stamp() };
      patch(snapshotFailureFields(value));
    };

    // The snapshot publish refused for the working set, or `null` once a
    // publish commits: the header's notice follows it.
    const applyCondition = (value: WorkingSetCondition | null) => {
      condition = { value, at: stamp() };
      patch({ working_set_condition: value });
    };

    // The backup retention policy, `null` once cleared: the Backups tab's
    // editor and the keep-all warning follow it.
    const applyRetention = (value: RetentionPolicy | null) => {
      retention = { value, at: stamp() };
      patch({ backup_retention: value });
    };

    // Whether the server's creation has yet to finish: the header's notice and
    // Start's hold follow it.
    const applyUnfinished = (value: boolean) => {
      unfinished = { value, at: stamp() };
      patch({ creation_incomplete: value });
    };

    // Whether the server has an enabled backup schedule: the keep-all warning
    // follows it.
    const applyBackingUp = (value: boolean) => {
      backingUp = { value, at: stamp() };
      patch({ has_enabled_backup_schedule: value });
    };

    // The Worker that holds the working set torn, `null` once a platform admin
    // clears it: the header's notice follows it.
    const applyTorn = (value: string | null) => {
      torn = { value, at: stamp() };
      patch({ working_set_torn_worker_id: value });
    };

    // The last crash, which the crash banner explains: a crashed status frame
    // carries it as its detail and reason, and a snapshot as the stored fields.
    const applyCrash = (value: Crash) => {
      crash = { value, at: stamp() };
      patch(crashFields(value));
    };

    // Whether the reconciler leaves the crash alone is the API's rule
    // (`Server.crash_not_restarted`), whose running-intent term
    // `crashNotRestarted` checks. A crashed frame is the newest thing about the
    // row, so its reason decides; an intent frame is a newer write, which
    // clears it.
    const applyNotRestarted = (value: boolean) => {
      notRestarted = { value, at: stamp() };
      patch({ crash_not_restarted: value });
    };

    const applyState = (state: string) => {
      observed = { value: state, at: stamp() };
      patch({ observed_state: state });
      // Once the server settles at rest there is no metrics stream
      // (WEBUI_SPEC.md 7.2); drop the windowed samples so the strip falls back
      // to the idle copy instead of freezing the last numbers.
      if (atRest(normalizeState(state))) {
        sampled = false;
        setMetrics([]);
      }
    };

    // The state whose live transition carried the current status detail. A
    // snapshot carries no live detail (only a crash's is stored), so it keeps
    // the detail only while it still reports that same state.
    let detailState: string | null = null;

    const onFrame = (frame: ServerFrame) => {
      if (frame.kind === "status") {
        // A change of the server's intent says nothing about its observed
        // state, so the crash detail stands.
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
          // The API stores this report's reason and detail as the last crash,
          // "" as none.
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
      // gap: the stream dropped frames (slow-client overflow), which are never
      // replayed. Mark the log buffer and refetch the detail query once.
      logStore.appendGap();
      refetch();
    };

    // Lines emitted between a drop and the reconnect are lost for good, so mark
    // the drop point with the same gap marker. `wasOpen` gates it: no marker
    // before the first open, and the failed reconnect attempts that follow a
    // drop (each fires onDown again) do not stack markers.
    let wasOpen = false;
    // True only until the socket's first connect outcome. Any later open (a
    // reopen after a drop, an open after failed initial connects, or a rotation
    // reconnect, which `wasOpen` never sees: rotation tears down without
    // onDown) follows a window whose status frames may have been missed, so it
    // refetches the detail query once. The first open needs no refetch: the
    // mount fetch covers it.
    let pristine = true;

    const handlers = {
      onFrame,
      onOpen: () => {
        if (!pristine) {
          // Transitions between the onDown refetch and this reopen were lost
          // for good.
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
        // One refetch picks up the latest observed state while the socket is
        // down; logs and metrics are not polled.
        refetch();
      },
      onAccessLost: () => {
        accessLost = true;
        if (wasOpen) {
          wasOpen = false;
          logStore.appendGap();
        }
        // Reset the detail query, so the page shows what the next read answers:
        // a refusal other than a 404 would leave the cached server on screen.
        queryClient.resetQueries({ queryKey: key });
      },
    };
    const connect = () => {
      const started = new ServerEventsClient(communityId, serverId, handlers);
      started.start();
      return started;
    };
    let client = connect();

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
