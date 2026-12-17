/**
 * Per-server events WebSocket client (WEBUI_SPEC.md 6.4, 6.5, 7.2).
 *
 * A thin wrapper over the shared {@link EventsSocketClient} core
 * (`eventsSocket.ts`) for one open server-detail page's events stream
 * (`WS /communities/{cid}/servers/{sid}/events?streams=…`). The core owns the
 * socket lifecycle (connect, backoff reconnect, reconnect-on-rotate, teardown);
 * this module builds the stream-subscription URL and parses the API's typed
 * frames (`_frame` in events.py: `{stream, ts, payload}`, no `server_id` on the
 * per-server stream) into a discriminated {@link ServerFrame}, including the
 * status `snapshot` the API sends on subscribe and after every gap that dropped
 * status frames.
 *
 * One connection per open detail page, shared by all tabs (Overview, Console):
 * the caller subscribes to all three streams once and routes parsed frames to
 * each tab's consumer (WEBUI_SPEC.md 7.2).
 */

import { api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { EventsSocketClient, wsOrigin } from "./eventsSocket.ts";

/** The subscribable streams (the GAP marker is always delivered, never asked). */
export type Stream = "status" | "log" | "metrics";

/** A server's backup retention policy, as the API stores it (#1841). */
export type RetentionPolicy = Record<string, unknown>;

/**
 * The snapshot publish the data plane last refused for the server's working
 * set, and the lost files it named (#900).
 */
export type WorkingSetCondition =
  components["schemas"]["WorkingSetConditionResponse"];

/**
 * A parsed status frame. It sets the server state fields it carries: an
 * observed transition carries `state` + optional crash detail, a change of the
 * server's intent carries `desiredState` (#3428), a placement or release
 * carries `assignedWorkerId`, `null` once released (#3818), a refusal of
 * the stop's final snapshot carries `finalSnapshotRefusal`, which a release
 * clears to `null` (#4054), a final snapshot that failed carries
 * `snapshotFailure`, its fields `null` once cleared (#3977), a snapshot
 * publish refused for the working set carries `workingSetCondition`, `null`
 * once a publish commits (#900), a write of the backup retention policy
 * carries `backupRetention`, `null` once cleared (#4169), the end of the server's creation carries
 * `creationIncomplete: false` (#4068), a write of one of its backup
 * schedules carries `hasEnabledBackupSchedule` (#4167), and the mark of a
 * working set a Worker holds torn carries `tornWorkerId`, `null` once a
 * platform admin clears it (#3204). `reason` names a crash
 * the Worker classified (e.g. `forge_install_failed`, issue #1093); it is empty
 * for an unclassified crash and for every other state.
 */
export interface StatusFrame {
  kind: "status";
  state?: string;
  desiredState?: string;
  assignedWorkerId?: string | null;
  finalSnapshotRefusal?: string | null;
  snapshotFailure?: SnapshotFailure;
  workingSetCondition?: WorkingSetCondition | null;
  backupRetention?: RetentionPolicy | null;
  creationIncomplete?: boolean;
  hasEnabledBackupSchedule?: boolean;
  tornWorkerId?: string | null;
  detail: string;
  reason: string;
}

/** A parsed log line: the text and which std stream it came from. */
export interface LogFrame {
  kind: "log";
  line: string;
  stream: "stdout" | "stderr";
}

/** A parsed metrics sample (cpu in milli-cores, memory in bytes, players). */
export interface MetricsFrame {
  kind: "metrics";
  cpuMillis: number;
  memoryBytes: number;
  playerCount: number;
  /**
   * The online players' names as the server's `list` printed them, at most
   * 100, so it can be shorter than `playerCount`. `[]` when nobody is online,
   * `null` when the Worker could not read them (WEBUI_SPEC.md 2.6).
   */
  playerNames: string[] | null;
}

/**
 * The last crash the API stores with a server's observed state (#3281): the
 * reason the Worker classified it with and the Worker's detail, each `null`
 * when there is none. Both are `null` unless the server reads `crashed`.
 */
export interface Crash {
  reason: string | null;
  detail: string | null;
}

/**
 * The final snapshot of the server's last stop that failed (#3977): the reason
 * and the Worker that still holds the working set, both `null` for none.
 */
export interface SnapshotFailure {
  reason: string | null;
  workerId: string | null;
}

/**
 * The status snapshot the API sends on subscribe and after every gap that
 * dropped status frames (#1795):
 * the server's persisted observed state and, when the API reports them, its
 * desired state (#3428), assigned Worker (#3818), last crash and whether the
 * reconciler leaves that crash alone (#3281), the final-snapshot refusal
 * (#4054), the failed final snapshot (#3977), the working-set condition
 * (#900), the backup retention policy (#4169), whether its creation has yet to finish (#4068), whether it has an
 * enabled backup schedule (#4167) and the Worker that holds its working set
 * torn (#3204). The live `detail` of any other state is not
 * stored, so it has no counterpart.
 */
export interface SnapshotFrame {
  kind: "snapshot";
  state: string;
  desiredState?: string;
  assignedWorkerId?: string | null;
  crash?: Crash;
  crashNotRestarted?: boolean;
  finalSnapshotRefusal?: string | null;
  snapshotFailure?: SnapshotFailure;
  workingSetCondition?: WorkingSetCondition | null;
  backupRetention?: RetentionPolicy | null;
  creationIncomplete?: boolean;
  hasEnabledBackupSchedule?: boolean;
  tornWorkerId?: string | null;
}

/** A gap marker: the client fell behind and missed events (best-effort). */
export interface GapFrame {
  kind: "gap";
}

export type ServerFrame =
  | StatusFrame
  | SnapshotFrame
  | LogFrame
  | MetricsFrame
  | GapFrame;

export interface ServerEventsCallbacks {
  /** A parsed frame from any subscribed stream (or the GAP marker). */
  onFrame: (frame: ServerFrame) => void;
  /** The connection opened (clear degraded). */
  onOpen: () => void;
  /** The connection went down and a reconnect is pending (enter degraded). */
  onDown: () => void;
  /** The user lost read access to the server, or it is gone; the socket stopped. */
  onAccessLost: () => void;
}

/**
 * Build the `wss?://…/api/communities/{cid}/servers/{sid}/events?streams=…`
 * URL. `streams` is the comma list the API's `_parse_streams` expects.
 */
export function serverEventsUrl(
  communityId: string,
  serverId: string,
  streams: readonly Stream[],
): string {
  const path = `/api/communities/${encodeURIComponent(communityId)}/servers/${encodeURIComponent(serverId)}/events`;
  const query = `?streams=${encodeURIComponent(streams.join(","))}`;
  return `${wsOrigin()}${path}${query}`;
}

/**
 * The `assigned_worker_id` a status or snapshot payload carries: the Worker's
 * id, `null` for none, or `undefined` when the payload does not carry it (or
 * carries something that is neither).
 */
export function assignmentOf(payload: object): string | null | undefined {
  if (!("assigned_worker_id" in payload)) {
    return undefined;
  }
  const { assigned_worker_id } = payload;
  return assigned_worker_id === null || typeof assigned_worker_id === "string"
    ? assigned_worker_id
    : undefined;
}

/**
 * The `final_snapshot_refusal` a status or snapshot payload carries: why the
 * Worker a stop still holds refused its final snapshot, `null` for none, or
 * `undefined` when the payload does not carry it (or carries something that is
 * neither).
 */
export function refusalOf(payload: object): string | null | undefined {
  if (!("final_snapshot_refusal" in payload)) {
    return undefined;
  }
  const { final_snapshot_refusal } = payload;
  return final_snapshot_refusal === null ||
    typeof final_snapshot_refusal === "string"
    ? final_snapshot_refusal
    : undefined;
}

/**
 * The failed final snapshot a status or snapshot payload carries (#3977), or
 * `undefined` when it does not carry both fields as a string or `null`.
 */
function snapshotFailureOf(payload: object): SnapshotFailure | undefined {
  if (
    !(
      "final_snapshot_failure" in payload &&
      "final_snapshot_failed_worker_id" in payload
    )
  ) {
    return undefined;
  }
  const {
    final_snapshot_failure: reason,
    final_snapshot_failed_worker_id: workerId,
  } = payload;
  const valid = (value: unknown) => value === null || typeof value === "string";
  return valid(reason) && valid(workerId)
    ? { reason: reason as string | null, workerId: workerId as string | null }
    : undefined;
}

/**
 * The `working_set_condition` a status or snapshot payload carries (#900): the
 * refusal, `null` for none, or `undefined` when the payload does not carry it
 * (or carries something that is neither).
 */
function workingSetConditionOf(
  payload: object,
): WorkingSetCondition | null | undefined {
  if (!("working_set_condition" in payload)) {
    return undefined;
  }
  const { working_set_condition: value } = payload;
  if (value === null) {
    return null;
  }
  if (typeof value !== "object" || Array.isArray(value)) {
    return undefined;
  }
  const { reason, affected_count, directories, truncated } = value as Record<
    string,
    unknown
  >;
  // A corrupt set's refusal names no files, so those three are null.
  return typeof reason === "string" &&
    (affected_count === null || typeof affected_count === "number") &&
    (directories === null || Array.isArray(directories)) &&
    (truncated === null || typeof truncated === "boolean")
    ? (value as WorkingSetCondition)
    : undefined;
}

/**
 * The `backup_retention` a status or snapshot payload carries: the server's
 * policy, `null` for none, or `undefined` when the payload does not carry it
 * (or carries something that is neither).
 */
export function retentionOf(
  payload: object,
): RetentionPolicy | null | undefined {
  if (!("backup_retention" in payload)) {
    return undefined;
  }
  const { backup_retention } = payload;
  return backup_retention === null ||
    (typeof backup_retention === "object" && !Array.isArray(backup_retention))
    ? (backup_retention as RetentionPolicy | null)
    : undefined;
}

/**
 * The `creation_incomplete` a status or snapshot payload carries (#4068), or
 * `undefined` when it does not carry it as a boolean.
 */
export function creationIncompleteOf(payload: object): boolean | undefined {
  if (!("creation_incomplete" in payload)) {
    return undefined;
  }
  const { creation_incomplete } = payload;
  return typeof creation_incomplete === "boolean"
    ? creation_incomplete
    : undefined;
}

/**
 * The `working_set_torn_worker_id` a status or snapshot payload carries
 * (#3204): the Worker that holds the server's working set torn, `null` for
 * none, or `undefined` when the payload does not carry it as either.
 */
export function tornWorkerOf(payload: object): string | null | undefined {
  if (!("working_set_torn_worker_id" in payload)) {
    return undefined;
  }
  const { working_set_torn_worker_id: value } = payload;
  return value === null || typeof value === "string" ? value : undefined;
}

/**
 * The `has_enabled_backup_schedule` a status or snapshot payload carries
 * (#4167), or `undefined` when it does not carry it as a boolean.
 */
export function backupScheduleOf(payload: object): boolean | undefined {
  if (!("has_enabled_backup_schedule" in payload)) {
    return undefined;
  }
  const { has_enabled_backup_schedule } = payload;
  return typeof has_enabled_backup_schedule === "boolean"
    ? has_enabled_backup_schedule
    : undefined;
}

/**
 * The last crash a snapshot payload carries, or `undefined` when it does not
 * carry both fields as a string or `null`.
 */
function crashOf(payload: object): Crash | undefined {
  if (!("crash_reason" in payload && "crash_detail" in payload)) {
    return undefined;
  }
  const { crash_reason: reason, crash_detail: detail } = payload;
  const valid = (value: unknown) => value === null || typeof value === "string";
  return valid(reason) && valid(detail)
    ? { reason: reason as string | null, detail: detail as string | null }
    : undefined;
}

/**
 * Parse a per-server wire frame into a {@link ServerFrame}, or null when it is
 * malformed or names a stream this client does not surface. The per-server
 * frame carries no `server_id` (one socket per server, so it is implied).
 */
export function parseServerFrame(raw: string): ServerFrame | null {
  let frame: unknown;
  try {
    frame = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof frame !== "object" || frame === null) {
    return null;
  }
  const { stream, payload } = frame as { stream?: unknown; payload?: unknown };
  if (stream === "gap") {
    return { kind: "gap" };
  }
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  if (stream === "status") {
    const { state, desired_state, detail, reason } = payload as {
      state?: unknown;
      desired_state?: unknown;
      detail?: unknown;
      reason?: unknown;
    };
    const assignedWorkerId = assignmentOf(payload);
    const finalSnapshotRefusal = refusalOf(payload);
    const snapshotFailure = snapshotFailureOf(payload);
    const workingSetCondition = workingSetConditionOf(payload);
    const backupRetention = retentionOf(payload);
    const creationIncomplete = creationIncompleteOf(payload);
    const hasEnabledBackupSchedule = backupScheduleOf(payload);
    const tornWorkerId = tornWorkerOf(payload);
    if (
      typeof state !== "string" &&
      typeof desired_state !== "string" &&
      assignedWorkerId === undefined &&
      finalSnapshotRefusal === undefined &&
      snapshotFailure === undefined &&
      workingSetCondition === undefined &&
      backupRetention === undefined &&
      creationIncomplete === undefined &&
      hasEnabledBackupSchedule === undefined &&
      tornWorkerId === undefined
    ) {
      return null;
    }
    return {
      kind: "status",
      ...(typeof state === "string" && { state }),
      ...(typeof desired_state === "string" && { desiredState: desired_state }),
      ...(assignedWorkerId !== undefined && { assignedWorkerId }),
      ...(finalSnapshotRefusal !== undefined && { finalSnapshotRefusal }),
      ...(snapshotFailure !== undefined && { snapshotFailure }),
      ...(workingSetCondition !== undefined && { workingSetCondition }),
      ...(backupRetention !== undefined && { backupRetention }),
      ...(creationIncomplete !== undefined && { creationIncomplete }),
      ...(hasEnabledBackupSchedule !== undefined && {
        hasEnabledBackupSchedule,
      }),
      ...(tornWorkerId !== undefined && { tornWorkerId }),
      detail: typeof detail === "string" ? detail : "",
      reason: typeof reason === "string" ? reason : "",
    };
  }
  if (stream === "snapshot") {
    const { state, desired_state } = payload as {
      state?: unknown;
      desired_state?: unknown;
    };
    if (typeof state !== "string") {
      return null;
    }
    const assignedWorkerId = assignmentOf(payload);
    const finalSnapshotRefusal = refusalOf(payload);
    const snapshotFailure = snapshotFailureOf(payload);
    const workingSetCondition = workingSetConditionOf(payload);
    const backupRetention = retentionOf(payload);
    const creationIncomplete = creationIncompleteOf(payload);
    const hasEnabledBackupSchedule = backupScheduleOf(payload);
    const tornWorkerId = tornWorkerOf(payload);
    const crash = crashOf(payload);
    const { crash_not_restarted } = payload as {
      crash_not_restarted?: unknown;
    };
    return {
      kind: "snapshot",
      state,
      ...(typeof desired_state === "string" && { desiredState: desired_state }),
      ...(assignedWorkerId !== undefined && { assignedWorkerId }),
      ...(crash !== undefined && { crash }),
      ...(typeof crash_not_restarted === "boolean" && {
        crashNotRestarted: crash_not_restarted,
      }),
      ...(finalSnapshotRefusal !== undefined && { finalSnapshotRefusal }),
      ...(snapshotFailure !== undefined && { snapshotFailure }),
      ...(workingSetCondition !== undefined && { workingSetCondition }),
      ...(backupRetention !== undefined && { backupRetention }),
      ...(creationIncomplete !== undefined && { creationIncomplete }),
      ...(hasEnabledBackupSchedule !== undefined && {
        hasEnabledBackupSchedule,
      }),
      ...(tornWorkerId !== undefined && { tornWorkerId }),
    };
  }
  if (stream === "log") {
    const { line, stream: src } = payload as {
      line?: unknown;
      stream?: unknown;
    };
    if (typeof line !== "string") {
      return null;
    }
    return {
      kind: "log",
      line,
      stream: src === "stderr" ? "stderr" : "stdout",
    };
  }
  if (stream === "metrics") {
    const { cpu_millis, memory_bytes, player_count, player_names } =
      payload as {
        cpu_millis?: unknown;
        memory_bytes?: unknown;
        player_count?: unknown;
        player_names?: unknown;
      };
    if (
      typeof cpu_millis !== "number" ||
      typeof memory_bytes !== "number" ||
      typeof player_count !== "number"
    ) {
      return null;
    }
    return {
      kind: "metrics",
      cpuMillis: cpu_millis,
      memoryBytes: memory_bytes,
      playerCount: player_count,
      playerNames:
        Array.isArray(player_names) &&
        player_names.every((name) => typeof name === "string")
          ? player_names
          : null,
    };
  }
  return null;
}

/** All three subscribable streams, the page-wide subscription (one socket). */
export const ALL_STREAMS: readonly Stream[] = ["status", "log", "metrics"];

/**
 * Owns one server events socket and its reconnect loop. Construct it, call
 * {@link start}, and {@link close} it on page leave. Not for reuse across
 * servers — make a new one per open detail page.
 */
export class ServerEventsClient {
  private readonly socket: EventsSocketClient;

  constructor(
    communityId: string,
    serverId: string,
    callbacks: ServerEventsCallbacks,
    random: () => number = Math.random,
  ) {
    this.socket = new EventsSocketClient(
      () => serverEventsUrl(communityId, serverId, ALL_STREAMS),
      {
        onMessage: (raw) => {
          const frame = parseServerFrame(raw);
          if (frame !== null) {
            callbacks.onFrame(frame);
          }
        },
        onOpen: callbacks.onOpen,
        onDown: callbacks.onDown,
        onAccessLost: callbacks.onAccessLost,
        // The server read: the same two-layer gate as the socket (membership,
        // `server:read` on this server, the server in this community), so
        // its success admits the user and its 403 / 404 refuses them.
        probeAccess: () =>
          api
            .get(
              apiPath("/api/communities/{community_id}/servers/{server_id}", {
                community_id: communityId,
                server_id: serverId,
              }),
            )
            .then(() => true),
      },
      random,
    );
  }

  /**
   * Open the socket and arm the reconnect loop. Call it once per instance:
   * like the socket's own start(), a second call opens a second socket.
   */
  start(): void {
    this.socket.start();
  }

  /** Tear down: stop reconnecting, drop rotation hook, close the socket. */
  close(): void {
    this.socket.close();
  }
}
