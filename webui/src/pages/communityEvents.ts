/**
 * Community events WebSocket client (WEBUI_SPEC.md 7.2, 7.6).
 *
 * A thin wrapper over the shared {@link EventsSocketClient} core
 * (`eventsSocket.ts`) for the dashboard's one community-scoped events stream
 * (`WS /communities/{cid}/events`, STATUS only). The core owns the socket
 * lifecycle (connect, backoff reconnect, reconnect-on-rotate, teardown); this
 * module supplies the community URL and parses the API's status frames, its
 * server-set frames (a server created or deleted, #3308), the status snapshot
 * it sends on subscribe and after every gap that dropped status or the server
 * set, and the GAP marker
 * (the client fell behind and frames were dropped).
 *
 * This module carries no React or TanStack Query: the caller supplies callbacks
 * for status frames and the degraded transitions, so the dashboard hook can
 * patch the query cache without entangling this client.
 */

import type { components } from "../api/schema";
import { fetchCapabilities } from "../permissions/capabilities.ts";
import { resolvePermission } from "../permissions/resolve.ts";
import {
  backoffDelayMs,
  EventsSocketClient,
  wsOrigin,
} from "./eventsSocket.ts";
import {
  assignmentOf,
  backupScheduleOf,
  creationIncompleteOf,
  type RetentionPolicy,
  refusalOf,
  retentionOf,
} from "./serverEvents.ts";

// Re-exported for the existing tests / callers that import it from here.
export { backoffDelayMs };

type ScheduleAction = components["schemas"]["ScheduleAction"];

/**
 * A STATUS frame from the community stream (`_community_frame` in events.py).
 * It sets the server state fields it carries: an observed transition carries
 * `state`, a change of the server's intent carries `desiredState` (#3428), a
 * placement or release carries `assignedWorkerId`, `null` once released
 * (#3818), a refusal of the stop's final snapshot carries
 * `finalSnapshotRefusal`, which a release clears to `null` (#4054), and a
 * write of the backup retention policy carries `backupRetention`, `null` once
 * cleared (#4169), the end of the server's creation carries
 * `creationIncomplete: false` (#4068), and a write of one of its backup
 * schedules carries `hasEnabledBackupSchedule` (#4167). A `crashed` transition
 * also carries the
 * crash reason the Worker classified, `""` when none, which decides whether
 * the reconciler leaves the crash alone (#3281).
 */
export interface StatusEvent {
  serverId: string;
  state?: string;
  desiredState?: string;
  assignedWorkerId?: string | null;
  finalSnapshotRefusal?: string | null;
  backupRetention?: RetentionPolicy | null;
  creationIncomplete?: boolean;
  hasEnabledBackupSchedule?: boolean;
  crashReason?: string;
}

/**
 * One server of the status snapshot: its observed state and, when the API
 * reports them, its desired state (#3428), assigned Worker (#3818), whether
 * the reconciler leaves its crash alone (#3281), the final-snapshot refusal
 * (#4054), the backup retention policy (#4169), whether its creation has
 * yet to finish (#4068) and whether it has an enabled backup schedule (#4167).
 */
export interface SnapshotEntry {
  serverId: string;
  state: string;
  desiredState?: string;
  assignedWorkerId?: string | null;
  crashNotRestarted?: boolean;
  finalSnapshotRefusal?: string | null;
  backupRetention?: RetentionPolicy | null;
  creationIncomplete?: boolean;
  hasEnabledBackupSchedule?: boolean;
}

/**
 * A NOTIFICATION frame from the community stream (`EventStream.NOTIFICATION`,
 * issue #1836): an operator notice about a scheduled action (#1838), as the
 * fields a UI words it from (#3909); `server_id` rides the community frame
 * (null for a server-agnostic notice). A `schedule_failed` notice carries how
 * the action ended, `failure`, or `unknown` when it may have run (#3660); a
 * `schedule_recovered` one ends a run of them (#2269). A `schedule_skipped`
 * one is a backup skipped because the store is low (#4151). `detail` is the
 * API's own English text, `""` when it has none.
 */
export type NotificationEvent = {
  serverId: string | null;
  action: ScheduleAction;
  detail: string;
} & (
  | { notificationKind: "schedule_failed"; outcome: "failure" | "unknown" }
  | { notificationKind: "schedule_recovered" }
  | { notificationKind: "schedule_skipped" }
);

const SCHEDULE_ACTIONS: ReadonlySet<string> = new Set<ScheduleAction>([
  "command",
  "start",
  "stop",
  "restart",
  "backup",
]);

function isScheduleAction(value: unknown): value is ScheduleAction {
  return typeof value === "string" && SCHEDULE_ACTIONS.has(value);
}

/**
 * A SERVERS frame from the community stream (#3308): a server of the
 * community was created or deleted. The server rides the community frame's
 * `server_id`.
 */
export interface ServerSetEvent {
  serverId: string;
  change: "created" | "deleted";
}

/**
 * A parsed community-stream frame: a routable STATUS, a NOTIFICATION, a
 * SERVERS change, the status SNAPSHOT (every server's observed and desired
 * state, sent on subscribe and after every gap that dropped status, #1795), or
 * the GAP marker.
 */
export type CommunityFrame =
  | ({ kind: "status" } & StatusEvent)
  | ({ kind: "notification" } & NotificationEvent)
  | ({ kind: "servers" } & ServerSetEvent)
  | { kind: "snapshot"; servers: SnapshotEntry[] }
  | { kind: "gap" };

export interface CommunityEventsCallbacks {
  /** A parsed STATUS frame for a known server in this community. */
  onStatus: (event: StatusEvent) => void;
  /** The status snapshot: the states of every server in the community. */
  onSnapshot: (servers: SnapshotEntry[]) => void;
  /** A parsed NOTIFICATION frame (operator notice, e.g. a schedule failure). */
  onNotification: (event: NotificationEvent) => void;
  /** A parsed SERVERS frame: a server of the community was created or deleted. */
  onServerSet: (event: ServerSetEvent) => void;
  /** The stream fell behind and dropped frames (slow-client overflow). */
  onGap: () => void;
  /** The connection opened (resubscribe / clear degraded). */
  onOpen: () => void;
  /** The connection went down and a reconnect is pending (enter degraded). */
  onDown: () => void;
  /** The user lost access to the community's servers; the socket stopped. */
  onAccessLost: () => void;
}

/** Build the `wss?://…/api/communities/{cid}/events` URL for `cid`. */
function eventsUrl(communityId: string): string {
  return `${wsOrigin()}/api/communities/${encodeURIComponent(communityId)}/events`;
}

/**
 * Parse a wire frame into a {@link CommunityFrame}, or null when it is neither
 * a routable STATUS/NOTIFICATION frame nor the GAP marker (an unknown stream or
 * a malformed body). The GAP marker is server-agnostic (`server_id` is null): it
 * means frames were dropped for an unknown set of servers, so the caller must
 * reconcile the whole list.
 */
export function parseCommunityFrame(raw: string): CommunityFrame | null {
  let frame: unknown;
  try {
    frame = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof frame !== "object" || frame === null) {
    return null;
  }
  const { stream, server_id, payload } = frame as {
    stream?: unknown;
    server_id?: unknown;
    payload?: unknown;
  };
  if (stream === "gap") {
    return { kind: "gap" };
  }
  if (stream === "notification") {
    return parseNotification(server_id, payload);
  }
  if (stream === "snapshot") {
    return parseSnapshot(payload);
  }
  if (stream === "servers") {
    return parseServerSet(server_id, payload);
  }
  if (stream !== "status" || typeof server_id !== "string") {
    return null;
  }
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const { state, desired_state, reason } = payload as {
    state?: unknown;
    desired_state?: unknown;
    reason?: unknown;
  };
  const assignedWorkerId = assignmentOf(payload);
  const finalSnapshotRefusal = refusalOf(payload);
  const backupRetention = retentionOf(payload);
  const creationIncomplete = creationIncompleteOf(payload);
  const hasEnabledBackupSchedule = backupScheduleOf(payload);
  if (
    typeof state !== "string" &&
    typeof desired_state !== "string" &&
    assignedWorkerId === undefined &&
    finalSnapshotRefusal === undefined &&
    backupRetention === undefined &&
    creationIncomplete === undefined &&
    hasEnabledBackupSchedule === undefined
  ) {
    return null;
  }
  return {
    kind: "status",
    serverId: server_id,
    ...(typeof state === "string" && { state }),
    ...(typeof desired_state === "string" && { desiredState: desired_state }),
    ...(assignedWorkerId !== undefined && { assignedWorkerId }),
    ...(finalSnapshotRefusal !== undefined && { finalSnapshotRefusal }),
    ...(backupRetention !== undefined && { backupRetention }),
    ...(creationIncomplete !== undefined && { creationIncomplete }),
    ...(hasEnabledBackupSchedule !== undefined && { hasEnabledBackupSchedule }),
    ...(state === "crashed" && {
      crashReason: typeof reason === "string" ? reason : "",
    }),
  };
}

/**
 * Parse a NOTIFICATION frame. `server_id` may be null (a server-agnostic
 * notice); the payload must carry a known `kind` and `action`, and a
 * `schedule_failed` one a known `outcome`, since the UI words the notice from
 * them. `detail` is optional and defaults to the empty string.
 */
function parseNotification(
  serverId: unknown,
  payload: unknown,
): CommunityFrame | null {
  if (serverId !== null && typeof serverId !== "string") {
    return null;
  }
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const { kind, action, outcome, detail } = payload as {
    kind?: unknown;
    action?: unknown;
    outcome?: unknown;
    detail?: unknown;
  };
  if (!isScheduleAction(action)) {
    return null;
  }
  const fields = {
    kind: "notification",
    serverId,
    action,
    detail: typeof detail === "string" ? detail : "",
  } as const;
  if (
    kind === "schedule_failed" &&
    (outcome === "failure" || outcome === "unknown")
  ) {
    return { ...fields, notificationKind: kind, outcome };
  }
  if (kind === "schedule_recovered" || kind === "schedule_skipped") {
    return { ...fields, notificationKind: kind };
  }
  return null;
}

/**
 * Parse a SERVERS frame. It names its server, and its payload's `change` is
 * `created` or `deleted`.
 */
function parseServerSet(
  serverId: unknown,
  payload: unknown,
): CommunityFrame | null {
  if (typeof serverId !== "string") {
    return null;
  }
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const { change } = payload as { change?: unknown };
  if (change !== "created" && change !== "deleted") {
    return null;
  }
  return { kind: "servers", serverId, change };
}

/**
 * Parse a SNAPSHOT frame's `{servers: [{server_id, state, desired_state,
 * assigned_worker_id, crash_not_restarted, final_snapshot_refusal,
 * backup_retention, creation_incomplete, has_enabled_backup_schedule}]}`
 * payload. A malformed entry
 * rejects the whole frame: a partial snapshot would misreport the community's
 * server set.
 */
function parseSnapshot(payload: unknown): CommunityFrame | null {
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const { servers } = payload as { servers?: unknown };
  if (!Array.isArray(servers)) {
    return null;
  }
  const parsed: SnapshotEntry[] = [];
  for (const entry of servers) {
    const { server_id, state, desired_state, crash_not_restarted } = (entry ??
      {}) as {
      server_id?: unknown;
      state?: unknown;
      desired_state?: unknown;
      crash_not_restarted?: unknown;
    };
    if (typeof server_id !== "string" || typeof state !== "string") {
      return null;
    }
    const assignedWorkerId = assignmentOf(entry as object);
    const finalSnapshotRefusal = refusalOf(entry as object);
    const backupRetention = retentionOf(entry as object);
    const creationIncomplete = creationIncompleteOf(entry as object);
    const hasEnabledBackupSchedule = backupScheduleOf(entry as object);
    parsed.push({
      serverId: server_id,
      state,
      ...(typeof desired_state === "string" && { desiredState: desired_state }),
      ...(assignedWorkerId !== undefined && { assignedWorkerId }),
      ...(typeof crash_not_restarted === "boolean" && {
        crashNotRestarted: crash_not_restarted,
      }),
      ...(finalSnapshotRefusal !== undefined && { finalSnapshotRefusal }),
      ...(backupRetention !== undefined && { backupRetention }),
      ...(creationIncomplete !== undefined && { creationIncomplete }),
      ...(hasEnabledBackupSchedule !== undefined && {
        hasEnabledBackupSchedule,
      }),
    });
  }
  return { kind: "snapshot", servers: parsed };
}

/**
 * Owns one community events socket and its reconnect loop. Construct it, call
 * {@link start}, and {@link close} it on community switch / sign-out. Not for
 * reuse across communities — make a new one per active community id.
 */
export class CommunityEventsClient {
  private readonly socket: EventsSocketClient;

  constructor(
    communityId: string,
    callbacks: CommunityEventsCallbacks,
    random: () => number = Math.random,
  ) {
    this.socket = new EventsSocketClient(
      () => eventsUrl(communityId),
      {
        onMessage: (raw) => {
          const frame = parseCommunityFrame(raw);
          if (frame === null) {
            return;
          }
          if (frame.kind === "gap") {
            callbacks.onGap();
            return;
          }
          if (frame.kind === "snapshot") {
            callbacks.onSnapshot(frame.servers);
            return;
          }
          if (frame.kind === "servers") {
            callbacks.onServerSet({
              serverId: frame.serverId,
              change: frame.change,
            });
            return;
          }
          if (frame.kind === "notification") {
            const { kind: _kind, ...event } = frame;
            callbacks.onNotification(event);
            return;
          }
          const { kind: _kind, ...event } = frame;
          callbacks.onStatus(event);
        },
        onOpen: callbacks.onOpen,
        onDown: callbacks.onDown,
        onAccessLost: callbacks.onAccessLost,
        // The caller's permissions in the community: refused 404 to a
        // non-member as the socket's handshake is. Membership-gated only, so
        // it answers a member without `server:read` too: the socket's gate is
        // community-level `server:read`, i.e. the member's role codes, never a
        // per-server grant — what `resolvePermission` with no resource
        // decides, as the API's checker does for a community-wide check.
        probeAccess: () =>
          fetchCapabilities(communityId).then((permissions) =>
            resolvePermission(permissions, "server:read"),
          ),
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
