/**
 * Live community status for the dashboard (WEBUI_SPEC.md 6.2, 7.2).
 *
 * Wires the framework-free {@link CommunityEventsClient} into the dashboard:
 * STATUS frames patch the per-community servers-list query cache in place
 * (`setQueryData`), so a card's pill and actions update without a refetch; a
 * frame for a server not in the loaded list (created after load) triggers one
 * list refetch to pick it up. While the socket is down it falls back to polling
 * the servers list every 10s and reports `degraded` so the dashboard can show
 * the live-degraded indicator. The API replays no missed frames, but it opens
 * every connection, and follows every GAP frame that dropped status or
 * server-set frames on a slow client, with a status snapshot of the whole
 * community, which patches the cache the same way. Every reconnect and every
 * GAP frame also triggers one list refetch.
 *
 * A live state outlives the list's REST reads: one received before the list has
 * loaded, or while a read is in flight, is re-applied when the response lands
 * unless that read's request started after it ({@link observeRestResponses}),
 * so an older response never rolls a pill back. The server set is reconciled
 * the same way: a live server missing from the landed list, or a listed server
 * missing from a newer snapshot, refetches it, and so does a newer server-set
 * frame: a server created elsewhere that the landed list lacks, or one deleted
 * elsewhere that it still holds.
 *
 * The client is recreated per active community id and torn down on switch /
 * unmount (sign-out unmounts the dashboard), so a stale community's socket
 * never patches another community's cache.
 */

import { hashKey, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ApiError } from "../api/client.ts";
import type { components } from "../api/schema";
import { type ToastVariant, useToast } from "../components/Toast.tsx";
import { useServerToast } from "../components/useServerToast.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import {
  type CommunityEventsCallbacks,
  CommunityEventsClient,
  type NotificationEvent,
  type ServerSetEvent,
  type SnapshotEntry,
  type StatusEvent,
} from "./communityEvents.ts";
import { observeRestResponses, stamp } from "./restReads.ts";
import type { RetentionPolicy } from "./serverEvents.ts";
import { NOT_RESTARTED_CRASH_REASONS } from "./serverState.ts";

type ServerResponse = components["schemas"]["ServerResponse"];

/** A live state value, stamped with when it was received. */
type Stamped<T = string> = { value: T; at: number };

/** The state fields a live write sets on a cached server. */
type Fields = Partial<
  Pick<
    ServerResponse,
    | "observed_state"
    | "desired_state"
    | "assigned_worker_id"
    | "final_snapshot_refusal"
    | "backup_retention"
    | "creation_incomplete"
    | "has_enabled_backup_schedule"
    | "crash_not_restarted"
  >
>;

/** Poll interval while degraded (WEBUI_SPEC.md 6.2: 10s status-only polling). */
const POLL_INTERVAL_MS = 10000;

/** How a schedule notice names its action (WEBUI_SPEC.md 6.13). */
const NOTICE_ACTION: Record<NotificationEvent["action"], TranslationKey> = {
  command: "schedules.notice.action.command",
  start: "schedules.notice.action.start",
  stop: "schedules.notice.action.stop",
  restart: "schedules.notice.action.restart",
  backup: "schedules.notice.action.backup",
};

/** The toast variant of each kind of schedule notice. */
const NOTICE_VARIANT: Record<
  NotificationEvent["notificationKind"],
  ToastVariant
> = {
  schedule_failed: "error",
  schedule_recovered: "success",
  // Sent once for a run of skips, so it stays until dismissed.
  schedule_skipped: "error",
};

/**
 * The words of a schedule notice: the action, and how it ended. An unknown
 * outcome is not called a failure, since the action may have run.
 */
function noticeMessage(event: NotificationEvent): string {
  const action = t(NOTICE_ACTION[event.action]);
  if (event.notificationKind === "schedule_recovered") {
    return t("schedules.notice.recovered", { action });
  }
  if (event.notificationKind === "schedule_skipped") {
    return t("schedules.notice.skipped", { action });
  }
  return t(
    event.outcome === "unknown"
      ? "schedules.notice.unknown"
      : "schedules.notice.failed",
    { action },
  );
}

/** The community-scoped servers-list query key (shared with DashboardPage). */
export function serversKey(communityId: string) {
  return ["communities", communityId, "servers"] as const;
}

/**
 * Subscribe to the community events stream for `communityId`. Returns whether
 * the dashboard is in degraded (polling) mode.
 */
export function useCommunityEvents(communityId: string): boolean {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const showServerToast = useServerToast();
  const [degraded, setDegraded] = useState(false);

  useEffect(() => {
    setDegraded(false);
    const key = serversKey(communityId);
    let pollTimer: ReturnType<typeof setInterval> | null = null;

    // Each server's live fields, each stamped with when it was received, until
    // a REST read supersedes it. They are stamped apart, as different frames
    // carry them: a read can supersede one and not another. `notRestarted` is
    // whether the reconciler leaves the server's crash alone.
    const observed = new Map<string, Stamped>();
    const desired = new Map<string, Stamped>();
    const assigned = new Map<string, Stamped<string | null>>();
    const refused = new Map<string, Stamped<string | null>>();
    const retained = new Map<string, Stamped<RetentionPolicy | null>>();
    const unfinished = new Map<string, Stamped<boolean>>();
    const backingUp = new Map<string, Stamped<boolean>>();
    const notRestarted = new Map<string, Stamped<boolean>>();
    // The latest snapshot's server set, until a REST read supersedes it.
    let members: { ids: Set<string>; at: number } | null = null;
    // Each server's latest server-set change, until a REST read or a snapshot
    // supersedes it.
    const changes = new Map<string, Stamped<ServerSetEvent["change"]>>();

    const refetch = () => {
      queryClient.invalidateQueries({ queryKey: key });
    };

    // The fields of each server's live states, to write over a REST response.
    const live = (id: string): Fields | null => {
      const state = observed.get(id);
      const intent = desired.get(id);
      const worker = assigned.get(id);
      const refusal = refused.get(id);
      const retention = retained.get(id);
      const creating = unfinished.get(id);
      const scheduled = backingUp.get(id);
      const held = notRestarted.get(id);
      if (
        state === undefined &&
        intent === undefined &&
        worker === undefined &&
        refusal === undefined &&
        retention === undefined &&
        creating === undefined &&
        scheduled === undefined &&
        held === undefined
      ) {
        return null;
      }
      return {
        ...(state !== undefined && { observed_state: state.value }),
        ...(intent !== undefined && { desired_state: intent.value }),
        ...(worker !== undefined && { assigned_worker_id: worker.value }),
        ...(refusal !== undefined && { final_snapshot_refusal: refusal.value }),
        ...(retention !== undefined && { backup_retention: retention.value }),
        ...(creating !== undefined && { creation_incomplete: creating.value }),
        ...(scheduled !== undefined && {
          has_enabled_backup_schedule: scheduled.value,
        }),
        ...(held !== undefined && { crash_not_restarted: held.value }),
      };
    };

    // Write `fields` over the cached list and reconcile its server set: a live
    // server it lacks was created after its read, a listed server a newer
    // snapshot lacks was deleted since, and a newer server-set frame names a
    // server created that it lacks or one deleted that it holds. Either way one
    // refetch loads the current set. Deferred until the list has loaded.
    //
    // A REST response or a snapshot replaces every state, so all live states
    // are written over it; a status frame writes only the fields it carries, so
    // it never rewrites a state another write (the optimistic transition
    // `useLifecycleMutation` puts in the cache) set since.
    const reconcile = (fields: (id: string) => Fields | null) => {
      const current = queryClient.getQueryData<ServerResponse[]>(key);
      if (current === undefined) {
        return;
      }
      if (current.some((s) => fields(s.id) !== null)) {
        queryClient.setQueryData<ServerResponse[]>(key, (servers) =>
          servers?.map((s) => {
            const update = fields(s.id);
            return update === null ? s : { ...s, ...update };
          }),
        );
      }
      const listed = new Set(current.map((s) => s.id));
      const created =
        [
          ...observed.keys(),
          ...desired.keys(),
          ...assigned.keys(),
          ...refused.keys(),
          ...retained.keys(),
          ...unfinished.keys(),
          ...backingUp.keys(),
        ].some((id) => !listed.has(id)) ||
        [...changes].some(
          ([id, change]) => change.value === "created" && !listed.has(id),
        );
      const deleted =
        (members !== null && current.some((s) => !members?.ids.has(s.id))) ||
        current.some((s) => changes.get(s.id)?.value === "deleted");
      if (created || deleted) {
        refetch();
      }
    };

    // The user lost access to this community's servers: removed, the community
    // deleted, or `server:read` revoked. The list's 404 or 403 says so, or the
    // socket's close by the same two checks. The socket stops until a list read
    // succeeds, which says that they have access again.
    let accessLost = false;
    const loseAccess = () => {
      accessLost = true;
      client.close();
      stopPolling();
      // The communities list drops one the user is no longer in.
      queryClient.invalidateQueries({ queryKey: ["communities"], exact: true });
    };

    const unobserve = observeRestResponses(
      queryClient,
      key,
      (readStartedAt) => {
        if (accessLost) {
          accessLost = false;
          client = connect();
        }
        for (const live of [
          observed,
          desired,
          assigned,
          refused,
          retained,
          unfinished,
          backingUp,
          notRestarted,
          changes,
        ]) {
          for (const [id, entry] of live) {
            if (entry.at < readStartedAt) {
              live.delete(id);
            }
          }
        }
        if (members !== null && members.at < readStartedAt) {
          members = null;
        }
        reconcile(live);
      },
    );

    const stopPolling = () => {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    };

    // The fallback while the socket is down: refetch the list every 10s.
    const startPolling = () => {
      if (pollTimer !== null) {
        return;
      }
      pollTimer = setInterval(refetch, POLL_INTERVAL_MS);
    };

    // A status frame sets the states it carries. Whether the reconciler leaves
    // a crash alone is the API's rule (`Server.crash_not_restarted`), whose
    // running-intent term `crashNotRestarted` checks: a crashed frame is the
    // newest thing about the row, so its reason decides, and an intent frame is
    // a newer write, which clears it.
    const applyStatus = (event: StatusEvent) => {
      const at = stamp();
      let held: boolean | undefined;
      if (event.desiredState !== undefined) {
        held = false;
      }
      if (event.crashReason !== undefined) {
        held = NOT_RESTARTED_CRASH_REASONS.has(event.crashReason);
      }
      if (held !== undefined) {
        notRestarted.set(event.serverId, { value: held, at });
      }
      if (event.state !== undefined) {
        observed.set(event.serverId, { value: event.state, at });
      }
      if (event.desiredState !== undefined) {
        desired.set(event.serverId, { value: event.desiredState, at });
      }
      if (event.assignedWorkerId !== undefined) {
        assigned.set(event.serverId, { value: event.assignedWorkerId, at });
      }
      if (event.finalSnapshotRefusal !== undefined) {
        refused.set(event.serverId, {
          value: event.finalSnapshotRefusal,
          at,
        });
      }
      if (event.backupRetention !== undefined) {
        retained.set(event.serverId, { value: event.backupRetention, at });
      }
      if (event.creationIncomplete !== undefined) {
        unfinished.set(event.serverId, {
          value: event.creationIncomplete,
          at,
        });
      }
      if (event.hasEnabledBackupSchedule !== undefined) {
        backingUp.set(event.serverId, {
          value: event.hasEnabledBackupSchedule,
          at,
        });
      }
      const carried: Fields = {
        ...(event.state !== undefined && { observed_state: event.state }),
        ...(event.desiredState !== undefined && {
          desired_state: event.desiredState,
        }),
        ...(event.assignedWorkerId !== undefined && {
          assigned_worker_id: event.assignedWorkerId,
        }),
        ...(event.finalSnapshotRefusal !== undefined && {
          final_snapshot_refusal: event.finalSnapshotRefusal,
        }),
        ...(event.backupRetention !== undefined && {
          backup_retention: event.backupRetention,
        }),
        ...(event.creationIncomplete !== undefined && {
          creation_incomplete: event.creationIncomplete,
        }),
        ...(event.hasEnabledBackupSchedule !== undefined && {
          has_enabled_backup_schedule: event.hasEnabledBackupSchedule,
        }),
        ...(held !== undefined && { crash_not_restarted: held }),
      };
      reconcile((id) => (id === event.serverId ? carried : null));
    };

    // The snapshot is every server's current states and the community's whole
    // server set: it replaces the live states and the membership.
    const applySnapshot = (servers: SnapshotEntry[]) => {
      const at = stamp();
      observed.clear();
      desired.clear();
      assigned.clear();
      refused.clear();
      retained.clear();
      unfinished.clear();
      backingUp.clear();
      notRestarted.clear();
      changes.clear();
      for (const s of servers) {
        observed.set(s.serverId, { value: s.state, at });
        if (s.desiredState !== undefined) {
          desired.set(s.serverId, { value: s.desiredState, at });
        }
        if (s.assignedWorkerId !== undefined) {
          assigned.set(s.serverId, { value: s.assignedWorkerId, at });
        }
        if (s.finalSnapshotRefusal !== undefined) {
          refused.set(s.serverId, { value: s.finalSnapshotRefusal, at });
        }
        if (s.backupRetention !== undefined) {
          retained.set(s.serverId, { value: s.backupRetention, at });
        }
        if (s.creationIncomplete !== undefined) {
          unfinished.set(s.serverId, { value: s.creationIncomplete, at });
        }
        if (s.hasEnabledBackupSchedule !== undefined) {
          backingUp.set(s.serverId, { value: s.hasEnabledBackupSchedule, at });
        }
        if (s.crashNotRestarted !== undefined) {
          notRestarted.set(s.serverId, { value: s.crashNotRestarted, at });
        }
      }
      members = { ids: new Set(observed.keys()), at };
      reconcile(live);
    };

    // A server created or deleted elsewhere changes the server set the list
    // holds: it is reconciled by the change, as by a snapshot's set.
    const applyServerSet = (event: ServerSetEvent) => {
      changes.set(event.serverId, { value: event.change, at: stamp() });
      reconcile(() => null);
    };

    // True only until the socket's first connect outcome. Any later open (a
    // reopen after a drop, an open after failed initial connects, or a rotation
    // reconnect) follows a window whose status frames are never replayed, so it
    // refetches the list once. The first open needs no refetch: the mount fetch
    // covers it.
    let pristine = true;

    // An operator notice about a scheduled action is a toast of its kind's
    // variant, worded from the frame's fields in the viewer's language; the
    // API's detail, its own English text, is the line under it. A notice about
    // a server names it, and a failure collapses only with the same notice
    // about that server, as a lifecycle toast does. For a server the list does
    // not hold yet, it shows unnamed, still kept apart by the id.
    const notify = (event: NotificationEvent) => {
      const message = noticeMessage(event);
      const variant = NOTICE_VARIANT[event.notificationKind];
      const detail = event.detail !== "" ? event.detail : undefined;
      const server = queryClient
        .getQueryData<ServerResponse[]>(key)
        ?.find((s) => s.id === event.serverId);
      if (server !== undefined) {
        showServerToast(server, message, variant, detail);
      } else {
        showToast(message, variant, event.serverId ?? undefined, detail);
      }
    };

    const handlers: CommunityEventsCallbacks = {
      onStatus: applyStatus,
      onSnapshot: applySnapshot,
      onNotification: notify,
      onServerSet: applyServerSet,
      onGap: () => {
        // The stream fell behind and may have dropped status frames for any of
        // the servers: one list refetch reconciles them.
        refetch();
      },
      onOpen: () => {
        stopPolling();
        if (!pristine) {
          // Transitions between the last poll tick (or the drop itself) and
          // this reopen were lost for good.
          refetch();
        }
        pristine = false;
        setDegraded(false);
      },
      onDown: () => {
        // Reported on the first failure and every later one; each re-enters
        // degraded and arms the poll if it is not running.
        pristine = false;
        setDegraded(true);
        startPolling();
      },
      onAccessLost: () => {
        loseAccess();
        // Reset the list rather than only refetch it, since a failed refetch
        // keeps the cached rows on screen.
        queryClient.resetQueries({ queryKey: key });
      },
    };
    const connect = () => {
      const started = new CommunityEventsClient(communityId, handlers);
      started.start();
      return started;
    };
    let client = connect();

    // The list may be refused before the socket's own check. Its rows go too, or
    // the next read that fails otherwise would show them again. The read that
    // the reset sends is refused in turn, and changes nothing more.
    const unwatch = queryClient.getQueryCache().subscribe((event) => {
      if (
        event.type === "updated" &&
        event.query.queryHash === hashKey(key) &&
        event.action.type === "error" &&
        event.action.error instanceof ApiError &&
        (event.action.error.status === 403 ||
          event.action.error.status === 404) &&
        !accessLost
      ) {
        loseAccess();
        if (event.query.state.data !== undefined) {
          queryClient.resetQueries({ queryKey: key });
        }
      }
    });

    return () => {
      client.close();
      stopPolling();
      unobserve();
      unwatch();
    };
  }, [communityId, queryClient, showToast, showServerToast]);

  return degraded;
}
