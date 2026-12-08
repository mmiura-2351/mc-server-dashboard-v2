import {
  QueryClient,
  QueryClientProvider,
  type QueryFunction,
  useQuery,
} from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAccessToken, setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { setLanguage, type TranslationKey, t } from "../i18n/index.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { stampedQueryFn } from "./restReads.ts";
import { serversKey, useCommunityEvents } from "./useCommunityEvents.ts";
import { transitionalState } from "./useLifecycleMutation.ts";

const CID = "c1";

function statusFrame(serverId: string, state: string) {
  return JSON.stringify({
    stream: "status",
    ts: "t",
    payload: { state, detail: "" },
    server_id: serverId,
  });
}

function gapFrame() {
  return JSON.stringify({
    stream: "gap",
    ts: "t",
    payload: {},
    server_id: null,
  });
}

function snapshotFrame(servers: [string, string][]) {
  return JSON.stringify({
    stream: "snapshot",
    ts: "t",
    payload: {
      servers: servers.map(([server_id, state]) => ({ server_id, state })),
    },
    server_id: null,
  });
}

// A schedule notice says what ran and how it ended, which the toast words
// (#3909).
const STOP_FAILED = {
  kind: "schedule_failed",
  action: "stop",
  outcome: "failure",
  detail: "worker unavailable",
};

function notificationFrame(serverId: string, payload: object = STOP_FAILED) {
  return JSON.stringify({
    stream: "notification",
    ts: "t",
    payload,
    server_id: serverId,
  });
}

function snapshotWithIntent(servers: [string, string, string][]) {
  return JSON.stringify({
    stream: "snapshot",
    ts: "t",
    payload: {
      servers: servers.map(([server_id, state, desired_state]) => ({
        server_id,
        state,
        desired_state,
      })),
    },
    server_id: null,
  });
}

function intentFrame(serverId: string, desiredState: string) {
  return JSON.stringify({
    stream: "status",
    ts: "t",
    payload: { desired_state: desiredState },
    server_id: serverId,
  });
}

function releaseFrame(serverId: string) {
  return JSON.stringify({
    stream: "status",
    ts: "t",
    payload: { assigned_worker_id: null },
    server_id: serverId,
  });
}

function serverRow(
  id: string,
  observed_state: string,
  desired_state?: string,
): { id: string; observed_state: string; desired_state?: string } {
  return desired_state === undefined
    ? { id, observed_state }
    : { id, observed_state, desired_state };
}

let degradedSeen = false;

function Probe({ communityId }: { communityId: string }) {
  degradedSeen = useCommunityEvents(communityId);
  return null;
}

function setup(seed: Row[] | undefined) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (seed !== undefined) {
    queryClient.setQueryData(serversKey(CID), seed);
  }
  const refetchSpy = vi.fn();
  // Stand in for the list query's refetch: invalidate calls into the client.
  queryClient.getQueryCache().subscribe((event) => {
    if (event.type === "updated" && event.action.type === "invalidate") {
      refetchSpy();
    }
  });
  // Counts resync requests by call. (The cache-event spy undercounts repeats:
  // with no observer to refetch and clear `isInvalidated`, only the first
  // invalidation of a query emits an "invalidate" event.)
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <ToastProvider>{children}</ToastProvider>
    </QueryClientProvider>
  );
  render(<Probe communityId={CID} />, { wrapper });
  return { queryClient, refetchSpy, invalidateSpy };
}

describe("useCommunityEvents", () => {
  let restore: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    restore = installMockWebSocket();
    setAccessToken("tok-1");
    degradedSeen = false;
  });

  afterEach(() => {
    restore();
    clearAccessToken();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    setLanguage("en");
  });

  it("patches the cached server's observed_state on a status event", () => {
    const { queryClient } = setup([serverRow("s1", "stopped")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(statusFrame("s1", "running"));
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { id: "s1", observed_state: "running" },
    ]);
  });

  it("patches the cached server's desired_state on an intent frame (#3428)", () => {
    const { queryClient } = setup([serverRow("s1", "stopped", "stopped")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(intentFrame("s1", "running"));
    });
    // An intent is a newer write than any crash, so it clears the flag (#3281).
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...serverRow("s1", "stopped", "running"), crash_not_restarted: false },
    ]);
  });

  // A frame sets only the fields it carries: neither an intent frame nor
  // another server's frame rewrites the pill `useLifecycleMutation.onMutate`
  // wrote over the snapshot's observed state while the request is open.
  it.each([
    ["start", "stopped", "running"],
    ["stop", "running", "stopped"],
  ] as const)(
    "keeps the optimistic %s pill under an intent frame (#3428)",
    (action, from, intent) => {
      const { queryClient } = setup([
        serverRow("s1", from, from),
        serverRow("s2", "running", "running"),
      ]);
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          snapshotWithIntent([
            ["s1", from, from],
            ["s2", "running", "running"],
          ]),
        );
      });
      act(() => {
        queryClient.setQueryData(serversKey(CID), [
          serverRow("s1", transitionalState(action), from),
          serverRow("s2", "running", "running"),
        ]);
      });

      act(() => {
        MockWebSocket.last().message(intentFrame("s1", intent));
        MockWebSocket.last().message(statusFrame("s2", "crashed"));
      });

      expect(queryClient.getQueryData(serversKey(CID))).toEqual([
        {
          ...serverRow("s1", transitionalState(action), intent),
          crash_not_restarted: false,
        },
        {
          ...serverRow("s2", "crashed", "running"),
          crash_not_restarted: false,
        },
      ]);
    },
  );

  it("patches whether the crash a crashed frame reports is restarted (#3281)", () => {
    const { queryClient } = setup([serverRow("s1", "running", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: {
            state: "crashed",
            detail: "installer ran out of memory",
            reason: "forge_install_out_of_memory",
          },
          server_id: "s1",
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...serverRow("s1", "crashed", "running"), crash_not_restarted: true },
    ]);

    // The operator's start is a newer write than the crash.
    act(() => {
      MockWebSocket.last().message(intentFrame("s1", "running"));
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...serverRow("s1", "crashed", "running"), crash_not_restarted: false },
    ]);
  });

  it("patches whether every cached server's crash is restarted from a snapshot (#3281)", () => {
    const { queryClient } = setup([serverRow("s1", "running", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "snapshot",
          ts: "t",
          payload: {
            servers: [
              {
                server_id: "s1",
                state: "crashed",
                crash_reason: "forge_install_java_incompatible",
                crash_detail: "java.lang.UnsupportedClassVersionError",
                crash_not_restarted: true,
              },
            ],
          },
          server_id: null,
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...serverRow("s1", "crashed", "running"), crash_not_restarted: true },
    ]);
  });

  it("patches the cached server's assigned_worker_id on a release frame (#3818)", () => {
    const { queryClient } = setup([
      { ...serverRow("s1", "stopped", "stopped"), assigned_worker_id: "w1" },
    ]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(releaseFrame("s1"));
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...serverRow("s1", "stopped", "stopped"), assigned_worker_id: null },
    ]);
  });

  // The dashboard's held Start tooltip follows the refusal live (#4057).
  it("patches the cached server's final_snapshot_refusal from a refusal frame and the release (#4057)", () => {
    const held = {
      ...serverRow("s1", "stopped", "stopped"),
      assigned_worker_id: "w1",
    };
    const { queryClient } = setup([{ ...held, final_snapshot_refusal: null }]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: { final_snapshot_refusal: "busy" },
          server_id: "s1",
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...held, final_snapshot_refusal: "busy" },
    ]);
    act(() => {
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: { assigned_worker_id: null, final_snapshot_refusal: null },
          server_id: "s1",
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...held, assigned_worker_id: null, final_snapshot_refusal: null },
    ]);
  });

  it("patches every cached server's final_snapshot_refusal from a snapshot (#4057)", () => {
    const held = {
      ...serverRow("s1", "stopped", "stopped"),
      assigned_worker_id: "w1",
    };
    const { queryClient } = setup([{ ...held, final_snapshot_refusal: null }]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "snapshot",
          ts: "t",
          payload: {
            servers: [
              {
                server_id: "s1",
                state: "stopped",
                desired_state: "stopped",
                assigned_worker_id: "w1",
                final_snapshot_refusal: "unavailable",
              },
            ],
          },
          server_id: null,
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...held, final_snapshot_refusal: "unavailable" },
    ]);
  });

  it("patches every cached server's assigned_worker_id from a snapshot (#3818)", () => {
    const { queryClient } = setup([
      { ...serverRow("s1", "stopped", "stopped"), assigned_worker_id: "w1" },
    ]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "snapshot",
          ts: "t",
          payload: {
            servers: [
              {
                server_id: "s1",
                state: "stopped",
                desired_state: "stopped",
                assigned_worker_id: null,
              },
            ],
          },
          server_id: null,
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { ...serverRow("s1", "stopped", "stopped"), assigned_worker_id: null },
    ]);
  });

  it("patches every cached server's desired_state from a snapshot (#3428)", () => {
    const { queryClient } = setup([serverRow("s1", "running", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "snapshot",
          ts: "t",
          payload: {
            servers: [
              { server_id: "s1", state: "crashed", desired_state: "stopped" },
            ],
          },
          server_id: null,
        }),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      serverRow("s1", "crashed", "stopped"),
    ]);
  });

  it("patches every cached server from a snapshot frame without a refetch", () => {
    const { queryClient, invalidateSpy } = setup([
      serverRow("s1", "stopped"),
      serverRow("s2", "running"),
    ]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        snapshotFrame([
          ["s1", "running"],
          ["s2", "crashed"],
        ]),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { id: "s1", observed_state: "running" },
      { id: "s2", observed_state: "crashed" },
    ]);
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("converges from the snapshot on a reconnect", () => {
    const { queryClient } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().fail();
    });
    act(() => {
      vi.advanceTimersByTime(30000);
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "stopped"]]));
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { id: "s1", observed_state: "stopped" },
    ]);
  });

  it("refetches the list when the snapshot names a server not loaded", () => {
    const { queryClient, invalidateSpy } = setup([serverRow("s1", "stopped")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        snapshotFrame([
          ["s1", "running"],
          ["s2", "starting"],
        ]),
      );
    });
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { id: "s1", observed_state: "running" },
    ]);
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: serversKey(CID) });
  });

  it("refetches the list when a loaded server is missing from the snapshot", () => {
    const { invalidateSpy } = setup([
      serverRow("s1", "stopped"),
      serverRow("s2", "stopped"),
    ]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "stopped"]]));
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: serversKey(CID) });
  });

  // The snapshot replaces the live states (#1795): a state a frame set for a
  // server the snapshot does not list goes with it, so that server no longer
  // counts as one the list lacks.
  it.each([
    ["assigned_worker_id", { assigned_worker_id: null }],
    ["final_snapshot_refusal", { final_snapshot_refusal: "busy" }],
  ] as const)(
    "drops a frame's %s for a server the snapshot does not list",
    (_name, payload) => {
      const { invalidateSpy } = setup([serverRow("s1", "stopped")]);
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          JSON.stringify({
            stream: "status",
            ts: "t",
            payload,
            server_id: "s2",
          }),
        );
      });
      // A server the list lacks: one refetch loads it.
      expect(invalidateSpy).toHaveBeenCalledTimes(1);

      act(() => {
        MockWebSocket.last().message(snapshotFrame([["s1", "stopped"]]));
      });
      // The snapshot lists s1 alone, as the list does: nothing to load.
      expect(invalidateSpy).toHaveBeenCalledTimes(1);
    },
  );

  it("ignores a snapshot that arrives before the list is loaded", () => {
    const { queryClient, invalidateSpy } = setup(undefined);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "running"]]));
    });
    expect(queryClient.getQueryData(serversKey(CID))).toBeUndefined();
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("refetches the list for an unknown server (created after load)", () => {
    const { refetchSpy } = setup([serverRow("s1", "running")]);
    refetchSpy.mockClear();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(statusFrame("s2", "starting"));
    });
    expect(refetchSpy).toHaveBeenCalledTimes(1);
  });

  it("engages degraded polling after a WS failure", () => {
    const { refetchSpy } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
    });
    expect(degradedSeen).toBe(false);

    act(() => {
      MockWebSocket.last().fail();
    });
    expect(degradedSeen).toBe(true);

    refetchSpy.mockClear();
    act(() => {
      vi.advanceTimersByTime(10000);
    });
    expect(refetchSpy).toHaveBeenCalledTimes(1);
  });

  it("disengages degraded mode and stops polling on WS recovery", () => {
    const { refetchSpy } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().fail();
    });
    expect(degradedSeen).toBe(true);

    // The reconnect timer fires; the new socket opens -> recovery.
    act(() => {
      vi.advanceTimersByTime(30000);
    });
    act(() => {
      MockWebSocket.last().open();
    });
    expect(degradedSeen).toBe(false);

    refetchSpy.mockClear();
    act(() => {
      vi.advanceTimersByTime(20000);
    });
    expect(refetchSpy).not.toHaveBeenCalled();
  });

  it("does not refetch on the pristine initial open", () => {
    const { invalidateSpy } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
    });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("refetches the list once on WS recovery", () => {
    const { invalidateSpy } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().fail();
    });
    act(() => {
      vi.advanceTimersByTime(30000); // poll ticks fire; reconnect timer fires
    });
    // Transitions between the last poll tick and the reopen would otherwise
    // be lost for good: the reopen itself must reconcile once.
    invalidateSpy.mockClear();
    act(() => {
      MockWebSocket.last().open();
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: serversKey(CID) });
  });

  it("refetches the list once on a rotation reconnect", () => {
    const { invalidateSpy } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
    });
    invalidateSpy.mockClear();
    act(() => {
      setAccessToken("tok-2");
    });
    act(() => {
      MockWebSocket.last().open();
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
  });

  // The toast words the notice from the frame's fields in the viewer's
  // language and names its server; the API's detail, its own English text,
  // is the line under it (#3909).
  it.each(["en", "ja"] as const)(
    "words a schedule notice in the viewer's language (%s)",
    (language) => {
      setLanguage(language);
      setup([{ ...serverRow("s1", "running"), name: "alpha" }]);
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(notificationFrame("s1"));
        MockWebSocket.last().message(
          notificationFrame("s1", {
            kind: "schedule_failed",
            action: "restart",
            outcome: "unknown",
            detail: "worker timed out",
          }),
        );
        MockWebSocket.last().message(
          notificationFrame("s1", {
            kind: "schedule_recovered",
            action: "backup",
            detail: "",
          }),
        );
        // A backup skipped because the store is low (#4151).
        MockWebSocket.last().message(
          notificationFrame("s1", {
            kind: "schedule_skipped",
            action: "backup",
            detail: "storage low",
          }),
        );
      });

      const about = (notice: TranslationKey, action: TranslationKey) =>
        t("common.toastAboutServer", {
          server: "alpha",
          message: t(notice, { action: t(action) }),
        });
      const failed = screen.getByText(
        about("schedules.notice.failed", "schedules.notice.action.stop"),
      );
      const unknown = screen.getByText(
        about("schedules.notice.unknown", "schedules.notice.action.restart"),
      );
      const recovered = screen.getByText(
        about("schedules.notice.recovered", "schedules.notice.action.backup"),
      );
      const skipped = screen.getByText(
        about("schedules.notice.skipped", "schedules.notice.action.backup"),
      );
      expect(within(failed).getByText("worker unavailable")).toHaveAttribute(
        "lang",
        "en",
      );
      expect(within(unknown).getByText("worker timed out")).toHaveAttribute(
        "lang",
        "en",
      );
      expect(recovered.querySelector(".toast-detail")).toBeNull();
      expect(within(skipped).getByText("storage low")).toHaveAttribute(
        "lang",
        "en",
      );
    },
  );

  // A notice of a failure is an error toast, which stays until it is
  // dismissed; the one that ends them is a success, which closes on its own
  // (#4267). A backup skipped for a low store is notified once, so it stays
  // too (#4151). The same for a server the list does not hold yet.
  it.each([
    ["schedule_failed", "failure", "alert"],
    ["schedule_failed", "unknown", "alert"],
    ["schedule_recovered", undefined, "status"],
    ["schedule_skipped", undefined, "alert"],
  ] as const)(
    "shows a %s notice (outcome %s) with role %s",
    (kind, outcome, role) => {
      setup([{ ...serverRow("s1", "running"), name: "alpha" }]);
      act(() => {
        MockWebSocket.last().open();
        for (const id of ["s1", "s9"]) {
          MockWebSocket.last().message(
            notificationFrame(id, {
              kind,
              action: "backup",
              outcome,
              detail: "",
            }),
          );
        }
      });
      const toasts = () =>
        [...document.querySelectorAll(".toast")].map((toast) =>
          toast.getAttribute("role"),
        );
      expect(toasts()).toEqual([role, role]);

      act(() => {
        vi.advanceTimersByTime(12000);
      });
      expect(toasts()).toEqual(role === "alert" ? [role, role] : []);
    },
  );

  // A notice about a server names it, and the same notice about two servers
  // stays two toasts, as a lifecycle toast does (#3862).
  it("names the server of a notification, one toast per server", () => {
    setup([
      { ...serverRow("s1", "running"), name: "alpha" },
      { ...serverRow("s2", "running"), name: "bravo" },
    ]);
    act(() => {
      MockWebSocket.last().open();
      for (const id of ["s1", "s2", "s1"]) {
        MockWebSocket.last().message(notificationFrame(id));
      }
    });

    const message = t("schedules.notice.failed", {
      action: t("schedules.notice.action.stop"),
    });
    const alpha = screen.getByText(`alpha: ${message}`).closest(".toast");
    expect(screen.getByText(`bravo: ${message}`)).toBeInTheDocument();
    expect(screen.getAllByRole("alert")).toHaveLength(2);
    expect(
      within(alpha as HTMLElement).getByText(
        t("common.toastRepeated", { count: 2 }),
      ),
    ).toBeInTheDocument();
  });

  // The list may not hold the server yet, as one created since it loaded: the
  // notice shows unnamed, but still apart from the same notice about another.
  it("keeps the notices of servers not loaded apart, unnamed", () => {
    setup([]);
    act(() => {
      MockWebSocket.last().open();
      for (const id of ["s8", "s9"]) {
        MockWebSocket.last().message(notificationFrame(id));
      }
    });

    expect(
      screen.getAllByText(
        t("schedules.notice.failed", {
          action: t("schedules.notice.action.stop"),
        }),
      ),
    ).toHaveLength(2);
  });

  it("does not patch the servers cache for a notification frame", () => {
    const { queryClient } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(notificationFrame("s1"));
    });
    // A notification is not a status change: the cached row is untouched.
    expect(queryClient.getQueryData(serversKey(CID))).toEqual([
      { id: "s1", observed_state: "running" },
    ]);
  });

  it("refetches the list on a gap frame (dropped status frames)", () => {
    const { invalidateSpy } = setup([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().open();
    });
    invalidateSpy.mockClear();
    act(() => {
      MockWebSocket.last().message(gapFrame());
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: serversKey(CID) });
  });

  // Removed from the community, the community deleted, or `server:read`
  // revoked mid-stream (#3313): the socket stops and the page reloads its list
  // (reset, so the cached rows do not stay on screen) and the communities
  // list, which drops a community the user left.
  it.each([4403, 4404])(
    "resets the list, refetches the communities and stops on a mid-stream %i",
    (code) => {
      const { queryClient, invalidateSpy } = setup([
        serverRow("s1", "running"),
      ]);
      act(() => {
        MockWebSocket.last().open();
      });
      act(() => {
        MockWebSocket.last().serverClose(code);
        vi.advanceTimersByTime(60000);
      });
      expect(queryClient.getQueryData(serversKey(CID))).toBeUndefined();
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["communities"],
        exact: true,
      });
      expect(MockWebSocket.instances).toHaveLength(1);
    },
  );

  // The same loss found by the probe after refused handshakes: the socket was
  // down, so the degraded poll was running, and it stops too.
  it("stops the degraded poll when the probe finds the community gone", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(null, { status: 404 })),
    );
    const { queryClient, refetchSpy } = setup([serverRow("s1", "running")]);
    for (let i = 0; i < 3; i++) {
      await act(async () => {
        MockWebSocket.last().fail();
        await vi.advanceTimersByTimeAsync(30000);
      });
    }
    expect(queryClient.getQueryData(serversKey(CID))).toBeUndefined();

    refetchSpy.mockClear();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60000);
    });
    expect(refetchSpy).not.toHaveBeenCalled();
    expect(MockWebSocket.instances).toHaveLength(3);
  });
});

type Row = ReturnType<typeof serverRow> & {
  name?: string;
  assigned_worker_id?: string | null;
  crash_reason?: string | null;
  crash_detail?: string | null;
  crash_not_restarted?: boolean;
  final_snapshot_refusal?: string | null;
};

function LiveProbe({ queryFn }: { queryFn: QueryFunction<Row[]> }) {
  // The page's order: the events hook, then the list query.
  degradedSeen = useCommunityEvents(CID);
  useQuery({ queryKey: serversKey(CID), queryFn });
  return null;
}

/**
 * A servers-list query whose REST responses the test resolves by hand, so a
 * response can land after a WS frame that is newer than its read (#3213).
 */
function setupDeferred({ retry = false }: { retry?: number | false } = {}) {
  const pending: {
    resolve: (rows: Row[]) => void;
    reject: (error: Error) => void;
  }[] = [];
  // Wrapped like the page's, so each attempt (retries included) is stamped.
  const queryFn = stampedQueryFn(
    () =>
      new Promise<Row[]>((resolve, reject) => {
        pending.push({ resolve, reject });
      }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry, retryDelay: 1000 } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <ToastProvider>{children}</ToastProvider>
    </QueryClientProvider>
  );
  render(<LiveProbe queryFn={queryFn} />, { wrapper });
  // Resolve the oldest outstanding REST read with `rows`.
  const respond = async (rows: Row[]) => {
    const attempt = pending.shift();
    expect(attempt).toBeDefined();
    await act(async () => {
      attempt?.resolve(rows);
      await vi.advanceTimersByTimeAsync(0);
    });
  };
  // Fail the oldest outstanding REST attempt (an HTTP error).
  const fail = async () => {
    const attempt = pending.shift();
    expect(attempt).toBeDefined();
    await act(async () => {
      attempt?.reject(new Error("503"));
      await vi.advanceTimersByTimeAsync(0);
    });
  };
  const cached = () => queryClient.getQueryData<Row[]>(serversKey(CID));
  return { queryClient, respond, fail, cached, pending };
}

describe("useCommunityEvents with REST reads in flight (#3213)", () => {
  let restore: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    restore = installMockWebSocket();
    setAccessToken("tok-1");
  });

  afterEach(() => {
    restore();
    clearAccessToken();
    vi.useRealTimers();
  });

  it("keeps a snapshot that arrives before the cold list load lands", async () => {
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "running"]]));
    });
    // The cold read captured the state before the transition.
    await respond([serverRow("s1", "stopped")]);
    expect(cached()).toEqual([{ id: "s1", observed_state: "running" }]);
  });

  it("keeps a status frame that arrives before the cold list load lands", async () => {
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(statusFrame("s1", "starting"));
    });
    await respond([serverRow("s1", "stopped")]);
    expect(cached()).toEqual([{ id: "s1", observed_state: "starting" }]);
  });

  it("keeps a reconnect snapshot over the older reopen refetch response", async () => {
    const { respond, cached, pending } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
    });
    await respond([serverRow("s1", "running")]);
    act(() => {
      MockWebSocket.last().fail();
    });
    // The drop's poll ticks and the reconnect timer fire; settle each read.
    act(() => {
      vi.advanceTimersByTime(30000);
    });
    while (pending.length > 0) {
      await respond([serverRow("s1", "running")]);
    }
    // The reopen starts a refetch; the snapshot lands before its response.
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "stopped"]]));
    });
    await respond([serverRow("s1", "running")]);
    expect(cached()).toEqual([{ id: "s1", observed_state: "stopped" }]);
  });

  it("lets a REST read started after the frame supersede it", async () => {
    // A worker disconnect commits `unknown` without a frame; a read that
    // started after the last frame is the newer truth.
    const { queryClient, respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
    });
    await respond([serverRow("s1", "stopped")]);
    act(() => {
      MockWebSocket.last().message(statusFrame("s1", "running"));
    });
    act(() => {
      queryClient.invalidateQueries({ queryKey: serversKey(CID) });
    });
    await respond([serverRow("s1", "unknown")]);
    expect(cached()).toEqual([{ id: "s1", observed_state: "unknown" }]);
  });

  // The same supersede for the intent (#3428), the assignment (#3818) and the
  // final-snapshot refusal (#4057): a read that started after the frame
  // repairs a frame that went missing since, so a lost release cannot hold
  // Start for good.
  it.each([
    [
      "desired_state",
      {
        stream: "status",
        ts: "t",
        payload: { desired_state: "running" },
        server_id: "s1",
      },
      serverRow("s1", "stopped", "stopped"),
    ],
    [
      "assigned_worker_id",
      {
        stream: "status",
        ts: "t",
        payload: { assigned_worker_id: "w1" },
        server_id: "s1",
      },
      { ...serverRow("s1", "stopped"), assigned_worker_id: null },
    ],
    [
      "final_snapshot_refusal",
      {
        stream: "status",
        ts: "t",
        payload: { final_snapshot_refusal: "busy" },
        server_id: "s1",
      },
      { ...serverRow("s1", "stopped"), final_snapshot_refusal: null },
    ],
  ] as const)(
    "lets a REST read started after the frame supersede its %s",
    async (_name, liveFrame, stored) => {
      const { queryClient, respond, cached } = setupDeferred();
      act(() => {
        MockWebSocket.last().open();
      });
      await respond([stored]);
      act(() => {
        MockWebSocket.last().message(JSON.stringify(liveFrame));
      });
      act(() => {
        queryClient.invalidateQueries({ queryKey: serversKey(CID) });
      });
      await respond([stored]);
      expect(cached()).toEqual([stored]);
    },
  );

  it("keeps a crash frame's flag over an older REST response (#3281)", async () => {
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: {
            state: "crashed",
            detail: "",
            reason: "forge_install_out_of_memory",
          },
          server_id: "s1",
        }),
      );
    });
    // The cold read captured the row before the crash.
    await respond([
      {
        ...serverRow("s1", "starting", "running"),
        crash_reason: null,
        crash_detail: null,
        crash_not_restarted: false,
      },
    ]);
    expect(cached()).toEqual([
      {
        ...serverRow("s1", "crashed", "running"),
        crash_reason: null,
        crash_detail: null,
        crash_not_restarted: true,
      },
    ]);
  });

  it("keeps a release frame that arrives before the cold list load lands (#3818)", async () => {
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(releaseFrame("s1"));
    });
    // The cold read captured the row before its release.
    await respond([
      { ...serverRow("s1", "stopped", "stopped"), assigned_worker_id: "w1" },
    ]);
    expect(cached()).toEqual([
      { ...serverRow("s1", "stopped", "stopped"), assigned_worker_id: null },
    ]);
  });

  it("keeps a refusal frame that arrives before the cold list load lands (#4057)", async () => {
    const held = {
      ...serverRow("s1", "stopped", "stopped"),
      assigned_worker_id: "w1",
    };
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: { final_snapshot_refusal: "busy" },
          server_id: "s1",
        }),
      );
    });
    // The cold read captured the row before the refusal.
    await respond([{ ...held, final_snapshot_refusal: null }]);
    expect(cached()).toEqual([{ ...held, final_snapshot_refusal: "busy" }]);
  });

  it("orders the observed state and the intent against a read separately (#3428)", async () => {
    // The status frame predates the read, so the read supersedes it; the
    // intent frame arrives while the read is in flight, so it stays on top.
    const { queryClient, respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
    });
    await respond([serverRow("s1", "stopped", "stopped")]);
    act(() => {
      MockWebSocket.last().message(statusFrame("s1", "running"));
    });
    act(() => {
      queryClient.invalidateQueries({ queryKey: serversKey(CID) });
    });
    act(() => {
      MockWebSocket.last().message(intentFrame("s1", "stopped"));
    });
    await respond([serverRow("s1", "unknown", "running")]);
    expect(cached()).toEqual([
      { ...serverRow("s1", "unknown", "stopped"), crash_not_restarted: false },
    ]);
  });
});

describe("useCommunityEvents server-set reconciliation on load (#3213)", () => {
  let restore: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    restore = installMockWebSocket();
    setAccessToken("tok-1");
  });

  afterEach(() => {
    restore();
    clearAccessToken();
    vi.useRealTimers();
  });

  it("refetches when the pre-load snapshot names a server the cold read missed", async () => {
    const { respond, cached, pending } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        snapshotFrame([
          ["s1", "running"],
          ["s2", "stopped"],
        ]),
      );
    });
    await respond([serverRow("s1", "running")]);
    // The cold read predates s2's creation: one list refetch loads it.
    expect(pending).toHaveLength(1);
    await respond([serverRow("s1", "running"), serverRow("s2", "stopped")]);
    expect(cached()).toEqual([
      { id: "s1", observed_state: "running" },
      { id: "s2", observed_state: "stopped" },
    ]);
    expect(pending).toHaveLength(0);
  });

  it("refetches when a pre-load status frame names a server the cold read missed", async () => {
    const { respond, pending } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(statusFrame("s2", "starting"));
    });
    await respond([serverRow("s1", "running")]);
    expect(pending).toHaveLength(1);
  });

  it("refetches when an empty pre-load snapshot shows the loaded server deleted", async () => {
    const { respond, cached, pending } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([]));
    });
    await respond([serverRow("s1", "stopped")]);
    expect(pending).toHaveLength(1);
    await respond([]);
    expect(cached()).toEqual([]);
    expect(pending).toHaveLength(0);
  });

  it("does not refetch when the pre-load snapshot matches the cold read", async () => {
    const { respond, pending } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "running"]]));
    });
    await respond([serverRow("s1", "stopped")]);
    expect(pending).toHaveLength(0);
  });
});

describe("useCommunityEvents with REST retries (#3213)", () => {
  let restore: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    restore = installMockWebSocket();
    setAccessToken("tok-1");
  });

  afterEach(() => {
    restore();
    clearAccessToken();
    vi.useRealTimers();
  });

  it("lets a retry started after the snapshot supersede it", async () => {
    const { respond, fail, cached } = setupDeferred({ retry: 1 });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "running"]]));
    });
    await fail();
    // The retry's request starts after the snapshot (and after a silent
    // worker-disconnect write): its response is the newer truth.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    await respond([serverRow("s1", "unknown")]);
    expect(cached()).toEqual([{ id: "s1", observed_state: "unknown" }]);
  });

  it("keeps a snapshot newer than the attempt that answers", async () => {
    const { respond, cached } = setupDeferred({ retry: 1 });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(snapshotFrame([["s1", "running"]]));
    });
    await respond([serverRow("s1", "stopped")]);
    expect(cached()).toEqual([{ id: "s1", observed_state: "running" }]);
  });
});
