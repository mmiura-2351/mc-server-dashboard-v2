import {
  QueryClient,
  QueryClientProvider,
  type QueryFunction,
  useQuery,
} from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { clearAccessToken, setAccessToken } from "../auth/tokenStore.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { stampedQueryFn } from "./restReads.ts";
import { serverKey } from "./serverKey.ts";
import { transitionalState } from "./useLifecycleMutation.ts";
import type { LogEntry } from "./useServerEvents.ts";
import {
  METRICS_WINDOW,
  type ServerEventsState,
  useLogs,
  useServerEvents,
} from "./useServerEvents.ts";

const CID = "c1";
const SID = "s1";

function frame(stream: string, payload: unknown) {
  return JSON.stringify({ stream, ts: "t", payload });
}

let state: ServerEventsState;
let logs: LogEntry[];

function Probe() {
  state = useServerEvents(CID, SID);
  logs = useLogs(state.logStore);
  return null;
}

// The store publishes what was appended on the next animation frame.
function nextFrame() {
  act(() => {
    vi.advanceTimersToNextFrame();
  });
}

function setup() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // Counts resync requests by call. (A cache-event spy would undercount here:
  // with no observer to refetch and clear `isInvalidated`, only the first
  // invalidation of a query emits an "invalidate" event.)
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const view = render(<Probe />, { wrapper });
  return { queryClient, invalidateSpy, view };
}

describe("useServerEvents", () => {
  let restore: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    restore = installMockWebSocket();
    setAccessToken("tok-1");
    // Repeated failed handshakes probe REST; keep it off the network.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    );
  });

  afterEach(() => {
    restore();
    clearAccessToken();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("routes log frames into the buffer color-keyed by std stream", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("log", { line: "a", stream: "stdout" }),
      );
      MockWebSocket.last().message(
        frame("log", { line: "b", stream: "stderr" }),
      );
    });
    nextFrame();
    expect(logs).toEqual([
      {
        id: expect.any(Number),
        kind: "line",
        line: "a",
        stripped: "a",
        stream: "stdout",
      },
      {
        id: expect.any(Number),
        kind: "line",
        line: "b",
        stripped: "b",
        stream: "stderr",
      },
    ]);
  });

  it("strips Minecraft formatting codes once at append time", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("log", { line: "§aGreen §cRed", stream: "stdout" }),
      );
    });
    nextFrame();
    expect(logs).toEqual([
      {
        id: expect.any(Number),
        kind: "line",
        line: "§aGreen §cRed",
        stripped: "Green Red",
        stream: "stdout",
      },
    ]);
  });

  it("appends a gap marker into the log buffer", () => {
    setup();
    act(() => {
      MockWebSocket.last().message(frame("gap", {}));
    });
    nextFrame();
    expect(logs).toEqual([{ id: expect.any(Number), kind: "gap" }]);
  });

  it("does not append a gap marker on the initial open", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
    });
    nextFrame();
    expect(logs).toEqual([]);
  });

  it("does not append a gap marker when connects fail before any open", () => {
    setup();
    act(() => {
      MockWebSocket.last().fail();
    });
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().fail();
    });
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().open();
    });
    nextFrame();
    expect(logs).toEqual([]);
  });

  it("marks a drop with one gap so lines lost while down are labeled", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("log", { line: "before", stream: "stdout" }),
      );
    });
    act(() => {
      MockWebSocket.last().fail();
    });
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("log", { line: "after", stream: "stdout" }),
      );
    });
    nextFrame();
    expect(logs).toEqual([
      {
        id: expect.any(Number),
        kind: "line",
        line: "before",
        stripped: "before",
        stream: "stdout",
      },
      { id: expect.any(Number), kind: "gap" },
      {
        id: expect.any(Number),
        kind: "line",
        line: "after",
        stripped: "after",
        stream: "stdout",
      },
    ]);
  });

  it("does not stack gap markers across repeated failed reconnects", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
    });
    act(() => {
      MockWebSocket.last().fail();
    });
    for (let i = 0; i < 3; i++) {
      act(() => {
        vi.advanceTimersByTime(30000);
        MockWebSocket.last().fail();
      });
    }
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().open();
    });
    nextFrame();
    expect(logs).toEqual([{ id: expect.any(Number), kind: "gap" }]);
  });

  it("does not append a gap marker on a rotation reconnect", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
    });
    act(() => {
      setAccessToken("tok-2");
    });
    act(() => {
      MockWebSocket.last().open();
    });
    nextFrame();
    expect(logs).toEqual([]);
  });

  it("windows metrics samples to the last N", () => {
    setup();
    act(() => {
      for (let i = 0; i < METRICS_WINDOW + 5; i++) {
        MockWebSocket.last().message(
          frame("metrics", {
            cpu_millis: i,
            memory_bytes: i * 10,
            player_count: i,
          }),
        );
      }
    });
    expect(state.metrics).toHaveLength(METRICS_WINDOW);
    // The oldest five were dropped: the window starts at sample 5.
    expect(state.metrics[0].cpuMillis).toBe(5);
    expect(state.metrics.at(-1)?.cpuMillis).toBe(METRICS_WINDOW + 4);
  });

  it("clears windowed metrics when a status frame settles at rest", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("metrics", { cpu_millis: 1, memory_bytes: 2, player_count: 3 }),
      );
    });
    expect(state.metrics).toHaveLength(1);

    // The server stops mid-view: drop the stale samples so the strip can fall
    // back to the idle copy instead of showing frozen numbers forever.
    act(() => {
      MockWebSocket.last().message(
        frame("status", { state: "stopped", detail: "" }),
      );
    });
    expect(state.metrics).toEqual([]);
  });

  it("keeps windowed metrics while a status frame is still live", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("metrics", { cpu_millis: 1, memory_bytes: 2, player_count: 3 }),
      );
      MockWebSocket.last().message(
        frame("status", { state: "running", detail: "" }),
      );
    });
    expect(state.metrics).toHaveLength(1);
  });

  it("patches the detail query observed_state on a status frame", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "starting",
    });
    act(() => {
      MockWebSocket.last().message(
        frame("status", { state: "running", detail: "" }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "running",
    });
  });

  it("patches the detail query observed_state from a snapshot frame", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "running",
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(frame("snapshot", { state: "stopped" }));
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "stopped",
    });
  });

  it("patches the detail query desired_state on an intent frame (#3428)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "crashed",
      desired_state: "stopped",
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { state: "crashed", detail: "exit 1" }),
      );
      MockWebSocket.last().message(
        frame("status", { desired_state: "running" }),
      );
    });
    // The intent says nothing about the crash, so its explanation still stands.
    // It is a newer write than the crash, so the reconciler may restart it.
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "crashed",
      desired_state: "running",
      crash_reason: null,
      crash_detail: "exit 1",
      crash_not_restarted: false,
    });
    expect(state.statusDetail).toBe("exit 1");
  });

  // An intent frame sets only the desired state: it does not rewrite the pill
  // `useLifecycleMutation.onMutate` wrote over the snapshot's observed state
  // while the request is open.
  it.each([
    ["start", "stopped", "running"],
    ["stop", "running", "stopped"],
  ] as const)(
    "keeps the optimistic %s pill under an intent frame (#3428)",
    (action, from, intent) => {
      const { queryClient } = setup();
      queryClient.setQueryData(serverKey(CID, SID), {
        id: SID,
        observed_state: from,
        desired_state: from,
      });
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          frame("snapshot", { state: from, desired_state: from }),
        );
      });
      act(() => {
        queryClient.setQueryData(serverKey(CID, SID), {
          id: SID,
          observed_state: transitionalState(action),
          desired_state: from,
        });
      });

      act(() => {
        MockWebSocket.last().message(
          frame("status", { desired_state: intent }),
        );
      });

      expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
        id: SID,
        observed_state: transitionalState(action),
        desired_state: intent,
        crash_not_restarted: false,
      });
    },
  );

  it("patches the detail query desired_state from a snapshot frame (#3428)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "running",
      desired_state: "running",
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("snapshot", { state: "stopped", desired_state: "stopped" }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
    });
  });

  it("patches the detail query assigned_worker_id on a release frame (#3818)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "w1",
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { assigned_worker_id: null }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
    });
  });

  it("patches the detail query assigned_worker_id from a snapshot frame (#3818)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("snapshot", {
          state: "running",
          desired_state: "running",
          assigned_worker_id: "w2",
        }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "running",
      desired_state: "running",
      assigned_worker_id: "w2",
    });
  });

  // The held notice follows the refusal live: a refusal recorded while the stop
  // holds its Worker, and the release that clears it.
  it("patches the detail query final_snapshot_refusal from a refusal frame and the release (#4057)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "w1",
      final_snapshot_refusal: null,
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { final_snapshot_refusal: "busy" }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "w1",
      final_snapshot_refusal: "busy",
    });
    act(() => {
      MockWebSocket.last().message(
        frame("status", {
          assigned_worker_id: null,
          final_snapshot_refusal: null,
        }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
      final_snapshot_refusal: null,
    });
  });

  it("patches the detail query final_snapshot_refusal from a snapshot frame (#4057)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "w1",
      final_snapshot_refusal: null,
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("snapshot", {
          state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: "w1",
          final_snapshot_refusal: "unavailable",
        }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "w1",
      final_snapshot_refusal: "unavailable",
    });
  });

  // A corrupt set's refusal names no files.
  it.each([
    {
      reason: "working_set_incomplete",
      affected_count: 1,
      directories: [{ directory: "world/region", missing: ["r.0.1.mca"] }],
      truncated: false,
    },
    {
      reason: "working_set_corrupt",
      affected_count: null,
      directories: null,
      truncated: null,
    },
  ])(
    "patches the detail query working_set_condition from its frames (#900): $reason",
    (condition) => {
      const { queryClient } = setup();
      queryClient.setQueryData(serverKey(CID, SID), {
        id: SID,
        observed_state: "running",
        working_set_condition: null,
      });
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          frame("status", { working_set_condition: condition }),
        );
      });
      expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
        id: SID,
        observed_state: "running",
        working_set_condition: condition,
      });
      act(() => {
        MockWebSocket.last().message(
          frame("status", { working_set_condition: null }),
        );
      });
      expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
        id: SID,
        observed_state: "running",
        working_set_condition: null,
      });
      act(() => {
        MockWebSocket.last().message(
          frame("snapshot", {
            state: "running",
            working_set_condition: condition,
          }),
        );
      });
      expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
        id: SID,
        observed_state: "running",
        working_set_condition: condition,
      });
    },
  );

  it("clears windowed metrics when a snapshot shows the server at rest", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("metrics", { cpu_millis: 1, memory_bytes: 2, player_count: 3 }),
      );
    });
    expect(state.metrics).toHaveLength(1);
    act(() => {
      MockWebSocket.last().message(frame("snapshot", { state: "stopped" }));
    });
    expect(state.metrics).toEqual([]);
  });

  it("keeps the status detail across a snapshot of the same state", () => {
    // Only a crash's detail is stored: a reconnect's snapshot carries none for
    // `unknown`, and the Worker's live explanation still describes it.
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { state: "unknown", detail: "cannot confirm" }),
      );
      MockWebSocket.last().message(frame("snapshot", { state: "unknown" }));
    });
    expect(state.statusDetail).toBe("cannot confirm");
  });

  it("patches the crash a crashed status frame explains into the detail query (#3281)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "running",
      crash_reason: null,
      crash_detail: null,
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", {
          state: "crashed",
          detail: "exit 1",
          reason: "forge_install_out_of_memory",
        }),
      );
    });
    // The crash is the newest write and its reason recurs, so the reconciler
    // leaves it alone.
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "crashed",
      crash_reason: "forge_install_out_of_memory",
      crash_detail: "exit 1",
      crash_not_restarted: true,
    });

    // An unclassified crash with no detail explains nothing: the earlier
    // crash's explanation does not stand in for it, and it is restarted.
    act(() => {
      MockWebSocket.last().message(
        frame("status", { state: "crashed", detail: "", reason: "" }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "crashed",
      crash_reason: null,
      crash_detail: null,
      crash_not_restarted: false,
    });
  });

  it("clears the not-restarted flag with an intent frame after the crash (#3281)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "crashed",
      desired_state: "stopped",
      crash_reason: "forge_install_out_of_memory",
      crash_detail: "exit 1",
      crash_not_restarted: true,
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { desired_state: "running" }),
      );
    });
    expect(
      queryClient.getQueryData<{ crash_not_restarted: boolean }>(
        serverKey(CID, SID),
      )?.crash_not_restarted,
    ).toBe(false);
  });

  it("patches the crash a snapshot frame carries into the detail query (#3281)", () => {
    const { queryClient } = setup();
    queryClient.setQueryData(serverKey(CID, SID), {
      id: SID,
      observed_state: "running",
      crash_reason: null,
      crash_detail: null,
    });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("snapshot", {
          state: "crashed",
          crash_reason: "forge_install_out_of_memory",
          crash_detail: "installer ran out of memory",
          crash_not_restarted: true,
        }),
      );
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "crashed",
      crash_reason: "forge_install_out_of_memory",
      crash_detail: "installer ran out of memory",
      crash_not_restarted: true,
    });
  });

  it("drops the status detail when a snapshot shows a different state", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { state: "unknown", detail: "worker lost" }),
      );
      MockWebSocket.last().message(frame("snapshot", { state: "crashed" }));
    });
    expect(state.statusDetail).toBe("");
  });

  it("goes degraded on loss and refetches the detail query once (status only)", () => {
    const { invalidateSpy } = setup();
    act(() => {
      MockWebSocket.last().open();
    });
    expect(state.degraded).toBe(false);

    act(() => {
      MockWebSocket.last().fail();
    });
    expect(state.degraded).toBe(true);
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: serverKey(CID, SID),
    });

    // Reopen resyncs once: frames from the down window are never replayed.
    invalidateSpy.mockClear();
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().open();
    });
    expect(state.degraded).toBe(false);
    expect(invalidateSpy).toHaveBeenCalledTimes(1);

    // No log/metrics polling.
    invalidateSpy.mockClear();
    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("does not refetch on the pristine initial open", () => {
    const { invalidateSpy } = setup();
    act(() => {
      MockWebSocket.last().open();
    });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("refetches on the first open after failed initial connects", () => {
    const { invalidateSpy } = setup();
    act(() => {
      MockWebSocket.last().fail();
    });
    // The onDown fallback refetched at drop time; the open must resync again
    // because up to a full backoff window has passed since.
    invalidateSpy.mockClear();
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().open();
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
  });

  it("refetches the detail query on a rotation reconnect", () => {
    const { invalidateSpy } = setup();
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
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: serverKey(CID, SID),
    });
  });

  it("refetches the detail query on a server-sent gap frame", () => {
    const { invalidateSpy } = setup();
    act(() => {
      MockWebSocket.last().open();
    });
    invalidateSpy.mockClear();
    act(() => {
      MockWebSocket.last().message(frame("gap", {}));
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: serverKey(CID, SID),
    });
  });

  it("issues one refetch per transition across a flapping connection", () => {
    const { invalidateSpy } = setup();
    act(() => {
      MockWebSocket.last().open();
    });
    invalidateSpy.mockClear();
    for (let i = 0; i < 2; i++) {
      act(() => {
        MockWebSocket.last().fail(); // one refetch: onDown REST fallback
      });
      act(() => {
        vi.advanceTimersByTime(30000);
        MockWebSocket.last().open(); // one refetch: reopen resync
      });
    }
    expect(invalidateSpy).toHaveBeenCalledTimes(4);
  });

  it("reconnects with the fresh token on rotation", () => {
    setup();
    act(() => {
      MockWebSocket.last().open();
    });
    act(() => {
      setAccessToken("tok-2");
    });
    expect(MockWebSocket.last().protocols).toEqual(["access_token", "tok-2"]);
  });

  it("tears down the socket on unmount", () => {
    const { view } = setup();
    const socket = MockWebSocket.last();
    act(() => {
      socket.open();
    });
    act(() => {
      view.unmount();
    });
    expect(socket.closed).toBe(true);

    // A late failure does not reconnect.
    act(() => {
      socket.fail();
      vi.advanceTimersByTime(60000);
    });
    expect(MockWebSocket.instances).toHaveLength(1);
  });

  // Access revoked or the server deleted mid-stream: the socket stops and the
  // detail query is reset, so the page leaves the cached server for its own
  // load-error state instead of reconnecting forever.
  it.each([4403, 4404])(
    "resets the detail query and stops on a mid-stream %i",
    (code) => {
      const { queryClient } = setup();
      queryClient.setQueryData(serverKey(CID, SID), {
        id: SID,
        observed_state: "running",
      });
      act(() => {
        MockWebSocket.last().open();
      });
      act(() => {
        MockWebSocket.last().serverClose(code);
        vi.advanceTimersByTime(60000);
      });
      expect(queryClient.getQueryData(serverKey(CID, SID))).toBeUndefined();
      expect(MockWebSocket.instances).toHaveLength(1);
    },
  );

  it("connects again once a read of the server succeeds after access was lost (#5629)", async () => {
    const { queryClient } = setup();
    act(() => MockWebSocket.last().open());
    act(() => MockWebSocket.last().serverClose(4404));
    const read = (queryFn: () => Promise<unknown>) =>
      act(async () => {
        await queryClient
          .fetchQuery({
            queryKey: serverKey(CID, SID),
            queryFn: stampedQueryFn(queryFn),
          })
          .catch(() => {});
      });

    await read(() => Promise.reject(new ApiError(404, undefined)));
    expect(MockWebSocket.instances).toHaveLength(1);

    await read(() => Promise.resolve({ id: SID, observed_state: "stopped" }));
    expect(MockWebSocket.instances).toHaveLength(2);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(frame("status", { state: "running" }));
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toMatchObject({
      observed_state: "running",
    });
    // The lines logged meanwhile are lost.
    nextFrame();
    expect(logs).toEqual([{ id: expect.any(Number), kind: "gap" }]);
  });

  it("appends local RCON echoes into the buffer", () => {
    setup();
    act(() => {
      state.appendLocal([
        { kind: "command", line: "say hi" },
        { kind: "output", line: "done" },
      ]);
    });
    nextFrame();
    expect(logs).toEqual([
      {
        id: expect.any(Number),
        kind: "command",
        line: "say hi",
        stripped: "say hi",
      },
      {
        id: expect.any(Number),
        kind: "output",
        line: "done",
        stripped: "done",
      },
    ]);
  });

  it("exposes the latest status detail from status frames", () => {
    setup();
    expect(state.statusDetail).toBe("");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", {
          state: "crashed",
          detail: "container exited unexpectedly",
        }),
      );
    });
    expect(state.statusDetail).toBe("container exited unexpectedly");

    // A new status frame replaces the previous detail.
    act(() => {
      MockWebSocket.last().message(
        frame("status", { state: "running", detail: "" }),
      );
    });
    expect(state.statusDetail).toBe("");
  });
});

type Detail = {
  id: string;
  observed_state: string;
  desired_state?: string;
  assigned_worker_id?: string | null;
  crash_reason?: string | null;
  crash_detail?: string | null;
  crash_not_restarted?: boolean;
  final_snapshot_refusal?: string | null;
};

function LiveProbe({ queryFn }: { queryFn: QueryFunction<Detail> }) {
  // The page's order: the events hook, then the detail query.
  state = useServerEvents(CID, SID);
  useQuery({ queryKey: serverKey(CID, SID), queryFn });
  return null;
}

/**
 * A detail query whose REST responses the test resolves by hand, so a response
 * can land after a WS frame that is newer than its read.
 */
function setupDeferred({ retry = false }: { retry?: number | false } = {}) {
  const pending: {
    resolve: (row: Detail) => void;
    reject: (error: Error) => void;
  }[] = [];
  // Wrapped like the page's, so each attempt (retries included) is stamped.
  const queryFn = stampedQueryFn(
    () =>
      new Promise<Detail>((resolve, reject) => {
        pending.push({ resolve, reject });
      }),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry, retryDelay: 1000 } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  render(<LiveProbe queryFn={queryFn} />, { wrapper });
  // Resolve the oldest outstanding REST read with `observed_state` (and any
  // further fields of the row).
  const respond = async (
    observed_state: string,
    fields: Partial<Detail> = {},
  ) => {
    const attempt = pending.shift();
    expect(attempt).toBeDefined();
    await act(async () => {
      attempt?.resolve({ id: SID, observed_state, ...fields });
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
  const cached = () =>
    queryClient.getQueryData<Detail>(serverKey(CID, SID))?.observed_state;
  return { queryClient, respond, fail, cached, pending };
}

describe("useServerEvents with REST reads in flight (#3213)", () => {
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

  it("keeps a snapshot that arrives before the cold detail load lands", async () => {
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(frame("snapshot", { state: "running" }));
    });
    // The cold read captured the state before the transition.
    await respond("stopped");
    expect(cached()).toBe("running");
  });

  it("keeps a status frame that arrives before the cold detail load lands", async () => {
    const { respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { state: "starting", detail: "" }),
      );
    });
    await respond("stopped");
    expect(cached()).toBe("starting");
  });

  it("keeps a reconnect snapshot over the older drop/reopen refetch response", async () => {
    const { respond, cached, pending } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
    });
    await respond("running");
    // The drop starts a status-only refetch whose read is still in flight
    // when the reconnect's snapshot lands.
    act(() => {
      MockWebSocket.last().fail();
    });
    act(() => {
      vi.advanceTimersByTime(30000);
      MockWebSocket.last().open();
      MockWebSocket.last().message(frame("snapshot", { state: "stopped" }));
    });
    while (pending.length > 0) {
      await respond("running");
    }
    expect(cached()).toBe("stopped");
  });

  it("keeps a crash frame's explanation over an older REST response (#3281)", async () => {
    const { queryClient, respond } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", {
          state: "crashed",
          detail: "java.lang.UnsupportedClassVersionError",
          reason: "forge_install_java_incompatible",
        }),
      );
    });
    // The cold read captured the row before the crash.
    await respond("starting", {
      crash_reason: null,
      crash_detail: null,
      crash_not_restarted: false,
    });
    expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
      id: SID,
      observed_state: "crashed",
      crash_reason: "forge_install_java_incompatible",
      crash_detail: "java.lang.UnsupportedClassVersionError",
      crash_not_restarted: true,
    });
  });

  it("keeps a release frame that arrives before the cold detail load lands (#3818)", async () => {
    const { queryClient, respond } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { assigned_worker_id: null }),
      );
    });
    // The cold read captured the row before its release.
    await respond("stopped", { assigned_worker_id: "w1" });
    expect(
      queryClient.getQueryData<Detail>(serverKey(CID, SID))?.assigned_worker_id,
    ).toBeNull();
  });

  it("keeps a refusal frame that arrives before the cold detail load lands (#4057)", async () => {
    const { queryClient, respond } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        frame("status", { final_snapshot_refusal: "busy" }),
      );
    });
    // The cold read captured the row before the refusal.
    await respond("stopped", {
      assigned_worker_id: "w1",
      final_snapshot_refusal: null,
    });
    expect(
      queryClient.getQueryData<Detail>(serverKey(CID, SID))
        ?.final_snapshot_refusal,
    ).toBe("busy");
  });

  it("lets a REST read started after the frame supersede it", async () => {
    // A read that started after the last frame is the newer truth: the frame of
    // a write since, here an `unknown`, may not have arrived.
    const { queryClient, respond, cached } = setupDeferred();
    act(() => {
      MockWebSocket.last().open();
    });
    await respond("stopped");
    act(() => {
      MockWebSocket.last().message(
        frame("status", { state: "running", detail: "" }),
      );
    });
    act(() => {
      queryClient.invalidateQueries({ queryKey: serverKey(CID, SID) });
    });
    await respond("unknown");
    expect(cached()).toBe("unknown");
  });

  // The same supersede for the intent, the assignment and the final-snapshot
  // refusal: a read that started after the frame repairs a frame that went
  // missing since, so a lost release cannot hold Start for good.
  it.each([
    ["desired_state", "desired_state", "stopped", "running"],
    ["assigned_worker_id", "assigned_worker_id", null, "w1"],
    ["final_snapshot_refusal", "final_snapshot_refusal", null, "busy"],
  ] as const)(
    "lets a REST read started after the frame supersede its %s",
    async (_name, field, stored, live) => {
      const { queryClient, respond } = setupDeferred();
      act(() => {
        MockWebSocket.last().open();
      });
      await respond("stopped", { [field]: stored });
      act(() => {
        MockWebSocket.last().message(frame("status", { [field]: live }));
      });
      act(() => {
        queryClient.invalidateQueries({ queryKey: serverKey(CID, SID) });
      });
      await respond("stopped", { [field]: stored });
      expect(
        queryClient.getQueryData<Detail>(serverKey(CID, SID))?.[field],
      ).toBe(stored);
    },
  );

  // The same supersede for the crash a crashed frame carries and the flag it
  // sets. The frame of a later state may go missing, and the flag also changes
  // with no frame: an edit bumps the row's `updated_at`, which re-arms one
  // restart.
  it.each([
    [
      "crash",
      "unknown",
      { crash_reason: null, crash_detail: null, crash_not_restarted: false },
    ],
    [
      "crash_not_restarted",
      "crashed",
      {
        crash_reason: "forge_install_out_of_memory",
        crash_detail: "java.lang.OutOfMemoryError",
        crash_not_restarted: false,
      },
    ],
  ] as const)(
    "lets a REST read started after a crashed frame supersede its %s",
    async (_name, observed, stored) => {
      const { queryClient, respond } = setupDeferred();
      act(() => {
        MockWebSocket.last().open();
      });
      await respond("running", {
        crash_reason: null,
        crash_detail: null,
        crash_not_restarted: false,
      });
      act(() => {
        MockWebSocket.last().message(
          frame("status", {
            state: "crashed",
            detail: "java.lang.OutOfMemoryError",
            reason: "forge_install_out_of_memory",
          }),
        );
      });
      act(() => {
        queryClient.invalidateQueries({ queryKey: serverKey(CID, SID) });
      });
      await respond(observed, stored);
      expect(queryClient.getQueryData(serverKey(CID, SID))).toEqual({
        id: SID,
        observed_state: observed,
        ...stored,
      });
    },
  );
});

describe("useServerEvents with REST retries (#3213)", () => {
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
      MockWebSocket.last().message(frame("snapshot", { state: "running" }));
    });
    await fail();
    // The retry's request starts after the snapshot, so its response is the
    // newer truth.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    await respond("unknown");
    expect(cached()).toBe("unknown");
  });

  it("keeps a snapshot newer than the attempt that answers", async () => {
    const { respond, cached } = setupDeferred({ retry: 1 });
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(frame("snapshot", { state: "running" }));
    });
    await respond("stopped");
    expect(cached()).toBe("running");
  });
});
