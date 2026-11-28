import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  resetForTesting as resetClientForTesting,
  setRefresher,
} from "../api/client.ts";
import {
  hardLogout,
  refreshForRetry,
  resetForTesting as resetSessionForTesting,
  signIn,
} from "../auth/session.ts";
import {
  clearAccessToken,
  getAccessToken,
  getAuthEpoch,
  setAccessToken,
} from "../auth/tokenStore.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import {
  backoffDelayMs,
  CommunityEventsClient,
  parseCommunityFrame,
  type StatusEvent,
} from "./communityEvents.ts";

const CID = "c1";

function statusFrame(serverId: string, state: string) {
  return JSON.stringify({
    stream: "status",
    ts: "2026-06-06T00:00:00Z",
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

function intentFrame(serverId: string, desiredState: string) {
  return JSON.stringify({
    stream: "status",
    ts: "2026-06-06T00:00:00Z",
    payload: { desired_state: desiredState },
    server_id: serverId,
  });
}

function releaseFrame(serverId: string) {
  return JSON.stringify({
    stream: "status",
    ts: "2026-06-06T00:00:00Z",
    payload: { assigned_worker_id: null },
    server_id: serverId,
  });
}

function snapshotFrame(
  servers: {
    server_id: string;
    state: string;
    desired_state?: string;
    assigned_worker_id?: string | null;
    crash_reason?: string | null;
    crash_detail?: string | null;
    crash_not_restarted?: boolean;
    final_snapshot_refusal?: string | null;
  }[],
) {
  return JSON.stringify({
    stream: "snapshot",
    ts: "2026-06-06T00:00:00Z",
    payload: { servers },
    server_id: null,
  });
}

function notificationFrame(serverId: string | null, payload: object) {
  return JSON.stringify({
    stream: "notification",
    ts: "2026-06-06T00:00:00Z",
    payload,
    server_id: serverId,
  });
}

describe("backoffDelayMs", () => {
  it("doubles the cap each attempt, capped at 30s", () => {
    // random()=1 would be the open upper bound; use just-below-1 to read the
    // capped step (full jitter floors random*step).
    const r = () => 0.999999;
    expect(backoffDelayMs(1, r)).toBe(999); // step 1000
    expect(backoffDelayMs(2, r)).toBe(1999); // step 2000
    expect(backoffDelayMs(3, r)).toBe(3999); // step 4000
    expect(backoffDelayMs(6, r)).toBe(31999 - 2000); // step capped: 30000-ish
    expect(backoffDelayMs(10, r)).toBeLessThanOrEqual(30000);
    expect(backoffDelayMs(10, r)).toBeGreaterThanOrEqual(29999);
  });

  it("keeps full jitter within [0, step]", () => {
    expect(backoffDelayMs(1, () => 0)).toBe(0);
    expect(backoffDelayMs(5, () => 0)).toBe(0);
    // Mid jitter is bounded by the step.
    expect(backoffDelayMs(3, () => 0.5)).toBe(2000); // 0.5 * 4000
  });
});

describe("parseCommunityFrame", () => {
  it("parses a status frame to {kind, serverId, state}", () => {
    expect(parseCommunityFrame(statusFrame("s1", "running"))).toEqual({
      kind: "status",
      serverId: "s1",
      state: "running",
    });
  });

  it("parses a snapshot frame to {kind, servers: [{serverId, state}]}", () => {
    expect(
      parseCommunityFrame(
        snapshotFrame([
          { server_id: "s1", state: "running" },
          { server_id: "s2", state: "stopped" },
        ]),
      ),
    ).toEqual({
      kind: "snapshot",
      servers: [
        { serverId: "s1", state: "running" },
        { serverId: "s2", state: "stopped" },
      ],
    });
  });

  it("parses the intent a status frame carries (#3428)", () => {
    expect(parseCommunityFrame(intentFrame("s1", "running"))).toEqual({
      kind: "status",
      serverId: "s1",
      desiredState: "running",
    });
  });

  it("parses each snapshot entry's desired state (#3428)", () => {
    expect(
      parseCommunityFrame(
        snapshotFrame([
          { server_id: "s1", state: "crashed", desired_state: "running" },
        ]),
      ),
    ).toEqual({
      kind: "snapshot",
      servers: [{ serverId: "s1", state: "crashed", desiredState: "running" }],
    });
  });

  it("parses the assignment a status frame carries (#3818)", () => {
    expect(parseCommunityFrame(releaseFrame("s1"))).toEqual({
      kind: "status",
      serverId: "s1",
      assignedWorkerId: null,
    });
    expect(
      parseCommunityFrame(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: { desired_state: "running", assigned_worker_id: "w1" },
          server_id: "s1",
        }),
      ),
    ).toEqual({
      kind: "status",
      serverId: "s1",
      desiredState: "running",
      assignedWorkerId: "w1",
    });
  });

  it("drops a status frame whose assignment is neither an id nor null", () => {
    expect(
      parseCommunityFrame(
        JSON.stringify({
          stream: "status",
          ts: "t",
          payload: { assigned_worker_id: 7 },
          server_id: "s1",
        }),
      ),
    ).toBeNull();
  });

  it("parses each snapshot entry's assignment (#3818)", () => {
    expect(
      parseCommunityFrame(
        snapshotFrame([
          {
            server_id: "s1",
            state: "stopped",
            desired_state: "stopped",
            assigned_worker_id: "w1",
          },
          { server_id: "s2", state: "stopped", assigned_worker_id: null },
        ]),
      ),
    ).toEqual({
      kind: "snapshot",
      servers: [
        {
          serverId: "s1",
          state: "stopped",
          desiredState: "stopped",
          assignedWorkerId: "w1",
        },
        { serverId: "s2", state: "stopped", assignedWorkerId: null },
      ],
    });
  });

  // A refusal of the stop's final snapshot is published on its own (#4054),
  // so a frame carrying only it is not malformed (#4057).
  it("parses a status frame that carries only the final-snapshot refusal (#4057)", () => {
    const refusalFrame = (payload: Record<string, unknown>) =>
      JSON.stringify({ stream: "status", ts: "t", payload, server_id: "s1" });
    expect(
      parseCommunityFrame(refusalFrame({ final_snapshot_refusal: "busy" })),
    ).toEqual({
      kind: "status",
      serverId: "s1",
      finalSnapshotRefusal: "busy",
    });
    expect(
      parseCommunityFrame(
        refusalFrame({
          assigned_worker_id: null,
          final_snapshot_refusal: null,
        }),
      ),
    ).toEqual({
      kind: "status",
      serverId: "s1",
      assignedWorkerId: null,
      finalSnapshotRefusal: null,
    });
    expect(
      parseCommunityFrame(refusalFrame({ final_snapshot_refusal: 7 })),
    ).toBeNull();
  });

  it("parses each snapshot entry's final-snapshot refusal (#4057)", () => {
    expect(
      parseCommunityFrame(
        snapshotFrame([
          {
            server_id: "s1",
            state: "stopped",
            final_snapshot_refusal: "unavailable",
          },
          { server_id: "s2", state: "stopped", final_snapshot_refusal: null },
          { server_id: "s3", state: "running" },
        ]),
      ),
    ).toEqual({
      kind: "snapshot",
      servers: [
        {
          serverId: "s1",
          state: "stopped",
          finalSnapshotRefusal: "unavailable",
        },
        { serverId: "s2", state: "stopped", finalSnapshotRefusal: null },
        { serverId: "s3", state: "running" },
      ],
    });
  });

  it("parses the crash reason a crashed status frame carries (#3281)", () => {
    const crashed = (detail: string, reason: string) =>
      JSON.stringify({
        stream: "status",
        ts: "t",
        payload: { state: "crashed", detail, reason },
        server_id: "s1",
      });
    expect(
      parseCommunityFrame(
        crashed("installer ran out of memory", "forge_install_out_of_memory"),
      ),
    ).toEqual({
      kind: "status",
      serverId: "s1",
      state: "crashed",
      crashReason: "forge_install_out_of_memory",
    });
    // An unclassified crash carries no reason.
    expect(parseCommunityFrame(crashed("", ""))).toEqual({
      kind: "status",
      serverId: "s1",
      state: "crashed",
      crashReason: "",
    });
    expect(
      parseCommunityFrame(statusFrame("s1", "running")),
    ).not.toHaveProperty("crashReason");
  });

  it("parses whether each snapshot entry's crash is restarted (#3281)", () => {
    expect(
      parseCommunityFrame(
        snapshotFrame([
          {
            server_id: "s1",
            state: "crashed",
            crash_reason: "forge_install_java_incompatible",
            crash_detail: "java.lang.UnsupportedClassVersionError",
            crash_not_restarted: true,
          },
        ]),
      ),
    ).toEqual({
      kind: "snapshot",
      servers: [{ serverId: "s1", state: "crashed", crashNotRestarted: true }],
    });
  });

  it("parses an empty snapshot (a community with no servers)", () => {
    expect(parseCommunityFrame(snapshotFrame([]))).toEqual({
      kind: "snapshot",
      servers: [],
    });
  });

  it("drops a malformed snapshot frame", () => {
    const snapshot = (payload: unknown) =>
      JSON.stringify({ stream: "snapshot", ts: "t", payload, server_id: null });
    expect(parseCommunityFrame(snapshot({}))).toBeNull();
    expect(parseCommunityFrame(snapshot({ servers: "s1" }))).toBeNull();
    expect(
      parseCommunityFrame(snapshot({ servers: [{ server_id: "s1" }] })),
    ).toBeNull();
    expect(
      parseCommunityFrame(snapshot({ servers: [{ state: "running" }] })),
    ).toBeNull();
  });

  it("parses the server-agnostic GAP marker", () => {
    expect(parseCommunityFrame(gapFrame())).toEqual({ kind: "gap" });
  });

  it("parses a schedule notice to its action, outcome and detail (#3909)", () => {
    expect(
      parseCommunityFrame(
        notificationFrame("s1", {
          kind: "schedule_failed",
          action: "stop",
          outcome: "unknown",
          detail: "worker timed out",
        }),
      ),
    ).toEqual({
      kind: "notification",
      serverId: "s1",
      notificationKind: "schedule_failed",
      action: "stop",
      outcome: "unknown",
      detail: "worker timed out",
    });
    expect(
      parseCommunityFrame(
        notificationFrame("s1", {
          kind: "schedule_recovered",
          action: "backup",
          detail: "",
        }),
      ),
    ).toEqual({
      kind: "notification",
      serverId: "s1",
      notificationKind: "schedule_recovered",
      action: "backup",
      detail: "",
    });
  });

  // The toast is worded from these fields, so a notice it cannot word is
  // dropped.
  it.each([
    { kind: "schedule_failed", action: "stop" },
    { kind: "schedule_failed", action: "stop", outcome: "skipped" },
    { kind: "schedule_failed", action: "reboot", outcome: "failure" },
    { kind: "schedule_recovered" },
    { kind: "backup_failed", action: "backup", outcome: "failure" },
  ])("drops a notification frame it cannot word: %o", (payload) => {
    expect(parseCommunityFrame(notificationFrame("s1", payload))).toBeNull();
  });

  it("drops a non-status/non-notification stream and malformed input", () => {
    expect(
      parseCommunityFrame(JSON.stringify({ stream: "log", server_id: "s1" })),
    ).toBeNull();
    expect(parseCommunityFrame("not json")).toBeNull();
    expect(
      parseCommunityFrame(
        JSON.stringify({ stream: "status", server_id: "s1" }),
      ),
    ).toBeNull();
    // A status frame setting neither state is malformed.
    expect(
      parseCommunityFrame(
        JSON.stringify({
          stream: "status",
          server_id: "s1",
          payload: { detail: "x" },
        }),
      ),
    ).toBeNull();
  });
});

/** A `GET /communities/{cid}/me/permissions` 200 with the given set. */
function permissionsResponse(
  permissions: string[],
  grants: {
    resource_type: string;
    resource_id: string;
    permissions: string[];
  }[] = [],
) {
  return new Response(JSON.stringify({ permissions, grants }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

describe("CommunityEventsClient", () => {
  let restore: () => void;

  beforeEach(() => {
    vi.useFakeTimers();
    restore = installMockWebSocket();
    setAccessToken("tok-1");
  });

  afterEach(() => {
    restore();
    clearAccessToken();
    resetClientForTesting();
    resetSessionForTesting();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  function makeClient(
    overrides: Partial<Parameters<typeof callbacks>[0]> = {},
  ) {
    const cb = callbacks(overrides);
    const client = new CommunityEventsClient(CID, cb.callbacks, () => 0.5);
    return { client, ...cb };
  }

  function callbacks(overrides: { onStatus?: (e: StatusEvent) => void } = {}) {
    const onStatus = vi.fn(overrides.onStatus);
    const onGap = vi.fn();
    const onNotification = vi.fn();
    const onSnapshot = vi.fn();
    const onOpen = vi.fn();
    const onDown = vi.fn();
    const onAccessLost = vi.fn();
    return {
      callbacks: {
        onStatus,
        onGap,
        onNotification,
        onServerSet: vi.fn(),
        onSnapshot,
        onOpen,
        onDown,
        onAccessLost,
      },
      onStatus,
      onSnapshot,
      onGap,
      onNotification,
      onOpen,
      onDown,
      onAccessLost,
    };
  }

  it("connects with the access token in the subprotocol header", () => {
    const { client } = makeClient();
    client.start();
    expect(MockWebSocket.last().url).toContain(
      `/api/communities/${CID}/events`,
    );
    expect(MockWebSocket.last().url).not.toContain("token=");
    expect(MockWebSocket.last().protocols).toEqual(["access_token", "tok-1"]);
    client.close();
  });

  it("fires onOpen on connect and onStatus for a parsed frame", () => {
    const { client, onOpen, onStatus } = makeClient();
    client.start();
    MockWebSocket.last().open();
    expect(onOpen).toHaveBeenCalledTimes(1);

    MockWebSocket.last().message(statusFrame("s1", "running"));
    expect(onStatus).toHaveBeenCalledWith({ serverId: "s1", state: "running" });
    client.close();
  });

  it("fires onStatus with the intent an intent frame carries", () => {
    const { client, onStatus } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().message(intentFrame("s1", "stopped"));
    expect(onStatus).toHaveBeenCalledWith({
      serverId: "s1",
      desiredState: "stopped",
    });
    client.close();
  });

  it("fires onStatus with the release a release frame carries", () => {
    const { client, onStatus } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().message(releaseFrame("s1"));
    expect(onStatus).toHaveBeenCalledWith({
      serverId: "s1",
      assignedWorkerId: null,
    });
    client.close();
  });

  it("fires onGap on a gap frame, not onStatus", () => {
    const { client, onGap, onStatus } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().message(gapFrame());
    expect(onGap).toHaveBeenCalledTimes(1);
    expect(onStatus).not.toHaveBeenCalled();
    client.close();
  });

  it("fires onSnapshot with every server's state on a snapshot frame", () => {
    const { client, onSnapshot, onStatus } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().message(
      snapshotFrame([{ server_id: "s1", state: "crashed" }]),
    );
    expect(onSnapshot).toHaveBeenCalledWith([
      { serverId: "s1", state: "crashed" },
    ]);
    expect(onStatus).not.toHaveBeenCalled();
    client.close();
  });

  it("fires onNotification on a notification frame, not onStatus", () => {
    const { client, onNotification, onStatus } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().message(
      notificationFrame("s1", {
        kind: "schedule_failed",
        action: "restart",
        outcome: "failure",
        detail: "worker unavailable",
      }),
    );
    expect(onNotification).toHaveBeenCalledWith({
      serverId: "s1",
      notificationKind: "schedule_failed",
      action: "restart",
      outcome: "failure",
      detail: "worker unavailable",
    });
    expect(onStatus).not.toHaveBeenCalled();
    client.close();
  });

  it("reconnects on close with backoff and resets backoff on open", () => {
    const { client, onDown, onOpen } = makeClient();
    client.start();
    const first = MockWebSocket.last();
    first.open(); // attempt reset to 0
    expect(onOpen).toHaveBeenCalledTimes(1);

    first.fail();
    expect(onDown).toHaveBeenCalledTimes(1);
    // attempt 1: step 1000, random 0.5 -> 500ms.
    vi.advanceTimersByTime(499);
    expect(MockWebSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(MockWebSocket.instances).toHaveLength(2);

    // A second failure before any open escalates the backoff to attempt 2.
    MockWebSocket.last().fail();
    vi.advanceTimersByTime(999); // step 2000 * 0.5 = 1000
    expect(MockWebSocket.instances).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(MockWebSocket.instances).toHaveLength(3);

    // Opening resets the backoff: the next failure is attempt 1 again (500ms).
    MockWebSocket.last().open();
    MockWebSocket.last().fail();
    vi.advanceTimersByTime(500);
    expect(MockWebSocket.instances).toHaveLength(4);
    client.close();
  });

  it("tears down cleanly on close: no socket, no reconnect", () => {
    const { client, onDown } = makeClient();
    client.start();
    const socket = MockWebSocket.last();
    socket.open();

    client.close();
    expect(socket.closed).toBe(true);

    // A late close event from the torn-down socket does not reconnect.
    socket.fail();
    vi.advanceTimersByTime(60000);
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(onDown).not.toHaveBeenCalled();
  });

  it("reconnects with the fresh token on rotation", () => {
    const { client } = makeClient();
    client.start();
    const first = MockWebSocket.last();
    first.open();
    expect(first.protocols).toEqual(["access_token", "tok-1"]);

    setAccessToken("tok-2"); // rotation
    expect(first.closed).toBe(true);
    const second = MockWebSocket.last();
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(second.protocols).toEqual(["access_token", "tok-2"]);
    client.close();
  });

  // The API closes the socket with 4419 when the token it was opened with
  // expires (#1862): reconnecting with that token would only fail the
  // handshake, so the session is refreshed first.
  it("refreshes the session on a 4419 close and reconnects with the fresh token", async () => {
    const refresher = vi.fn(async () => {
      setAccessToken("tok-2");
      return true;
    });
    setRefresher(refresher);
    const { client, onDown } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().serverClose(4419);
    expect(onDown).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(0);

    expect(refresher).toHaveBeenCalledTimes(1);
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(MockWebSocket.last().protocols).toEqual(["access_token", "tok-2"]);
    client.close();
  });

  // A mid-stream 4401 means the token is no longer accepted (its account was
  // deactivated or deleted, #3227): the refresh is what ends the session,
  // where a plain reconnect would fail its handshake forever.
  it("refreshes the session on a 4401 close instead of reconnecting with the rejected token", async () => {
    const refresher = vi.fn(async () => false); // the session is over
    setRefresher(refresher);
    const { client } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().serverClose(4401);
    await vi.advanceTimersByTimeAsync(0);

    expect(refresher).toHaveBeenCalledTimes(1);
    expect(MockWebSocket.instances).toHaveLength(1);
    client.close();
  });

  it("never reconnects with the expired token when the refresh fails", async () => {
    const refresher = vi.fn(async () => false); // transient: token unchanged
    setRefresher(refresher);
    const { client } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().serverClose(4419);
    await vi.advanceTimersByTimeAsync(60000);

    // The refresh is retried on the backoff; the expired token is never offered.
    expect(refresher.mock.calls.length).toBeGreaterThan(1);
    expect(MockWebSocket.instances).toHaveLength(1);

    refresher.mockImplementation(async () => {
      setAccessToken("tok-2");
      return true;
    });
    await vi.advanceTimersByTimeAsync(60000);
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(MockWebSocket.last().protocols).toEqual(["access_token", "tok-2"]);
    client.close();
  });

  // The socket refreshes through the same session core as the REST client, so
  // a refresh it began before the session changed must not hand it the old
  // user's token to reconnect with (#3224).
  it("never reconnects as the previous user when its refresh lands after a new sign-in", async () => {
    const pendingFetches: ((response: Response) => void)[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            pendingFetches.push(resolve);
          }),
      ),
    );
    setRefresher(refreshForRetry);
    const { client } = makeClient();
    client.start();
    MockWebSocket.last().open();
    MockWebSocket.last().serverClose(4419);
    await vi.advanceTimersByTimeAsync(0);
    expect(pendingFetches).toHaveLength(1);

    hardLogout();
    signIn("tok-B");
    pendingFetches[0](
      new Response(
        JSON.stringify({
          access_token: "late-tok-1",
          refresh_token: "ignored",
          token_type: "bearer",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    await vi.advanceTimersByTimeAsync(60000);

    expect(getAccessToken()).toBe("tok-B");
    const offered = MockWebSocket.instances.map((s) => s.protocols);
    expect(offered).not.toContainEqual(["access_token", "late-tok-1"]);
    client.close();
  });

  it("hands the refresher the epoch of the session whose token expired", async () => {
    const refresher = vi.fn(async () => false);
    setRefresher(refresher);
    signIn("tok-A");
    const { client } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().serverClose(4419);
    await vi.advanceTimersByTimeAsync(0);

    expect(refresher).toHaveBeenCalledWith(getAuthEpoch());
    client.close();
  });

  it("does not refresh on an ordinary close", async () => {
    const refresher = vi.fn(async () => true);
    setRefresher(refresher);
    const { client } = makeClient();
    client.start();
    MockWebSocket.last().open();

    MockWebSocket.last().fail();
    await vi.advanceTimersByTimeAsync(500);

    expect(refresher).not.toHaveBeenCalled();
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(MockWebSocket.last().protocols).toEqual(["access_token", "tok-1"]);
    client.close();
  });

  // A handshake refused for a rejected token is a bare 1006 to the browser
  // (#3313): after three in a row the client reads its community permissions
  // through the API client, whose 401 runs the shared refresh — a rotated token
  // then reconnects the socket, as for any refresh.
  it("probes the community permissions after three failed handshakes; their 401 refreshes the session", async () => {
    const fetchMock = vi.fn(async (_path: string, init: RequestInit) => {
      const auth = (init.headers as Record<string, string>).authorization;
      return auth === "Bearer tok-2"
        ? permissionsResponse(["server:read"])
        : new Response(null, { status: 401 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const refresher = vi.fn(async () => {
      setAccessToken("tok-2");
      return true;
    });
    setRefresher(refresher);
    const { client, onAccessLost } = makeClient();
    client.start();

    for (let i = 0; i < 3; i++) {
      MockWebSocket.last().fail();
      await vi.advanceTimersByTimeAsync(30000);
    }

    expect(fetchMock.mock.calls[0][0]).toBe(
      `/api/communities/${CID}/me/permissions`,
    );
    expect(refresher).toHaveBeenCalledTimes(1);
    expect(MockWebSocket.last().protocols).toEqual(["access_token", "tok-2"]);
    expect(onAccessLost).not.toHaveBeenCalled();
    client.close();
  });

  // The permissions read is membership-gated, so a member who lost
  // `server:read` still gets a 200 (#3426). The socket's gate is community-level
  // `server:read`: the member's role codes, never a per-server grant.
  it.each([
    ["holds community-level server:read", ["server:read"], [], "keeps it"],
    ["lacks server:read", ["member:read"], [], "loses it"],
    [
      "holds server:read only through a per-server grant",
      [],
      [
        {
          resource_type: "server",
          resource_id: "s1",
          permissions: ["server:read"],
        },
      ],
      "loses it",
    ],
  ])(
    "the probe after three failed handshakes: a member who %s %s",
    async (_label, permissions, grants, outcome) => {
      const accessLost = outcome === "loses it";
      const fetchMock = vi.fn(async () =>
        permissionsResponse(permissions, grants),
      );
      vi.stubGlobal("fetch", fetchMock);
      const { client, onAccessLost } = makeClient();
      client.start();

      for (let i = 0; i < 3; i++) {
        MockWebSocket.last().fail();
        await vi.advanceTimersByTimeAsync(30000);
      }

      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(onAccessLost).toHaveBeenCalledTimes(accessLost ? 1 : 0);
      // Lost access stops after the three refused handshakes; kept access
      // goes on reconnecting on the backoff.
      expect(MockWebSocket.instances).toHaveLength(accessLost ? 3 : 4);
      client.close();
    },
  );

  it("ignores a rotation to the same token", () => {
    const { client } = makeClient();
    client.start();
    MockWebSocket.last().open();

    setAccessToken("tok-1"); // no-op: same value, no rotation fired
    expect(MockWebSocket.instances).toHaveLength(1);
    client.close();
  });
});
