import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { installMockWebSocket } from "../test/mockWebSocket.ts";
import { CommunitySettingsPage } from "./CommunitySettingsPage.tsx";
import { ServerDetailPage } from "./ServerDetailPage.tsx";

const CID = "c1";
const SID = "s1";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return { ...actual, api: mockApi };
});

let mockCan: Can = () => true;
vi.mock("../permissions/ActiveCommunityProvider.tsx", () => ({
  useActiveCommunity: () => ({
    communityId: CID,
    setCommunityId: vi.fn(),
    communities: [{ id: CID, name: "Sakura" }],
  }),
}));
vi.mock("../permissions/useCan.ts", () => ({
  usePermissions: () => ({ status: "loaded", can: mockCan }),
}));

function serverResponse() {
  return {
    id: SID,
    community_id: CID,
    name: "survival",
    server_type: "paper",
    mc_edition: "java",
    mc_version: "1.21.6",
    game_port: 25565,
    desired_state: "running",
    observed_state: "running",
    observed_at: null,
    assigned_worker_id: "worker-a",
    final_snapshot_refusal: null,
    config: {},
    slug: "survival",
    join_hostname: null,
  };
}

function group(over: Record<string, unknown> = {}) {
  return {
    id: "g1",
    community_id: CID,
    kind: "op",
    name: "Admins",
    players: [{ uuid: "u1", username: "alice" }],
    ...over,
  };
}

// Route `api.get` by path: the detail page reads the server object, the Players
// tab reads the two group lists, and optionally the sessions list. The
// community-settings page behind the Players tab's link reads the community and,
// on its Groups tab, the community's servers.
function routeGet(opts: {
  attached?: unknown[];
  community?: unknown[];
  attachedError?: unknown;
  sessions?: unknown[];
}) {
  mockApi.get.mockImplementation((path: string) => {
    if (path.includes(`/servers/${SID}/sessions`)) {
      return Promise.resolve({ sessions: opts.sessions ?? [] });
    }
    if (path.endsWith(`/servers/${SID}/groups`)) {
      if (opts.attachedError !== undefined) {
        return Promise.reject(opts.attachedError);
      }
      return Promise.resolve(opts.attached ?? []);
    }
    if (path === `/api/communities/${CID}/groups`) {
      return Promise.resolve(opts.community ?? []);
    }
    if (path === `/api/communities/${CID}`) {
      return Promise.resolve({ id: CID, name: "Sakura" });
    }
    if (path === `/api/communities/${CID}/servers`) {
      return Promise.resolve([]);
    }
    return Promise.resolve(serverResponse());
  });
}

function renderTab() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <MemoryRouter initialEntries={[`/communities/${CID}/servers/${SID}`]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <Routes>
            <Route
              path="/communities/:cid/servers/:sid"
              element={<ServerDetailPage />}
            />
            <Route
              path="/communities/:cid/settings"
              element={<CommunitySettingsPage />}
            />
          </Routes>
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { ...result, queryClient };
}

async function openPlayers() {
  await screen.findByText("survival");
  fireEvent.click(
    screen.getByRole("tab", { name: t("serverDetail.tab.players") }),
  );
}

describe("ServerPlayersTab", () => {
  // Keep the events socket connected: a socket that closes invalidates the
  // detail query out from under the path-routed get mock.
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    mockApi.post.mockReset();
    mockApi.patch.mockReset();
    mockApi.put.mockReset();
    mockApi.delete.mockReset();
    mockCan = () => true;
  });
  afterEach(() => {
    restoreWs();
    vi.clearAllMocks();
  });

  it("lists attached groups with kind badges and member counts", async () => {
    routeGet({
      attached: [
        group({ id: "g1", kind: "op", name: "Admins", players: [{}, {}] }),
        group({ id: "g2", kind: "whitelist", name: "Friends", players: [{}] }),
        group({ id: "g3", kind: "op", name: "Guests", players: [] }),
      ],
    });
    renderTab();
    await openPlayers();

    expect(await screen.findByText("Admins")).toBeInTheDocument();
    expect(screen.getAllByText(t("players.kind.op"))).toHaveLength(2);
    expect(screen.getByText(t("players.kind.whitelist"))).toBeInTheDocument();
    // The count reads as the Groups tab's does.
    expect(screen.getByText("2 players")).toBeInTheDocument();
    expect(screen.getByText("1 player")).toBeInTheDocument();
    expect(screen.getByText("0 players")).toBeInTheDocument();
  });

  it("shows the empty state when no groups are attached", async () => {
    routeGet({ attached: [], community: [] });
    renderTab();
    await openPlayers();

    expect(await screen.findByText(t("players.empty"))).toBeInTheDocument();
  });

  it("shows a no-groups picker message when the community has zero groups", async () => {
    routeGet({ attached: [], community: [] });
    renderTab();
    await openPlayers();

    expect(
      await screen.findByText(t("players.attachNoGroups")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("players.attachEmpty")),
    ).not.toBeInTheDocument();
  });

  it("does not flash the no-groups picker message while the community query is loading", async () => {
    // The attached groups resolve; the community's never settle. The picker
    // must show the loading message, not the zero-groups empty state.
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith(`/servers/${SID}/groups`)) {
        return Promise.resolve([]);
      }
      if (path === `/api/communities/${CID}/groups`) {
        return new Promise(() => {});
      }
      return Promise.resolve(serverResponse());
    });
    renderTab();
    await openPlayers();

    expect(
      await screen.findByText(t("players.attachHeading")),
    ).toBeInTheDocument();
    expect(screen.getByText(t("players.loading"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("players.attachNoGroups")),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("players.attachEmpty")),
    ).not.toBeInTheDocument();
  });

  it("shows a load error, not the no-groups picker message, when the community's groups cannot be read (#5713)", async () => {
    routeGet({ attached: [] });
    const other = mockApi.get.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    mockApi.get.mockImplementation((path: string) =>
      path === `/api/communities/${CID}/groups`
        ? Promise.reject(new ApiError(500, {}))
        : other(path),
    );
    renderTab();
    await openPlayers();

    expect(await screen.findByText(t("players.loadError"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("players.attachNoGroups")),
    ).not.toBeInTheDocument();
  });

  it("shows the all-attached picker message when groups exist but all are attached", async () => {
    routeGet({
      attached: [group({ id: "g1", name: "Admins" })],
      community: [group({ id: "g1", name: "Admins" })],
    });
    renderTab();
    await openPlayers();

    expect(
      await screen.findByText(t("players.attachEmpty")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("players.attachNoGroups")),
    ).not.toBeInTheDocument();
  });

  it("attach picker excludes already-attached community groups", async () => {
    routeGet({
      attached: [group({ id: "g1", name: "Admins" })],
      community: [
        group({ id: "g1", name: "Admins" }),
        group({ id: "g2", name: "Builders" }),
      ],
    });
    renderTab();
    await openPlayers();

    await screen.findByText("Admins");
    expect(screen.getByText("Builders")).toBeInTheDocument();
    const attachButtons = screen.getAllByRole("button", {
      name: t("players.attach"),
    });
    expect(attachButtons).toHaveLength(1);
  });

  it("attaches a group with a PUT to the attach route", async () => {
    routeGet({
      attached: [],
      community: [group({ id: "g2", name: "Builders" })],
    });
    mockApi.put.mockResolvedValue(undefined);
    renderTab();
    await openPlayers();

    fireEvent.click(
      await screen.findByRole("button", { name: t("players.attach") }),
    );
    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g2/servers/${SID}`,
      );
    });
  });

  it("detaches a group with a DELETE to the attach route", async () => {
    routeGet({
      attached: [group({ id: "g1", name: "Admins" })],
      community: [],
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderTab();
    await openPlayers();

    fireEvent.click(
      await screen.findByRole("button", { name: t("players.detach") }),
    );
    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1/servers/${SID}`,
      );
    });
  });

  it.each([
    { act: "attach", attached: [], listed: "Admins" },
    { act: "detach", attached: ["g1", "g2"], listed: "Builders" },
  ] as const)(
    "shows an answered $act and frees the buttons before the list is read again (#5615)",
    async ({ act, attached, listed }) => {
      const groups = [
        group({ id: "g1", name: "Admins" }),
        group({ id: "g2", name: "Builders" }),
      ];
      routeGet({
        attached: groups.filter((g) => attached.some((id) => id === g.id)),
        community: groups,
      });
      mockApi.put.mockResolvedValue(undefined);
      mockApi.delete.mockResolvedValue(undefined);
      renderTab();
      await openPlayers();
      const [first] = await screen.findAllByRole("button", {
        name: t(`players.${act}`),
      });
      mockApi.get.mockImplementation(() => new Promise(() => {}));
      fireEvent.click(first);

      await waitFor(() =>
        expect(
          screen
            .getAllByRole("button", { name: t("players.detach") })
            .map((button) => button.closest("li")?.textContent),
        ).toEqual([expect.stringContaining(listed)]),
      );
      expect(
        screen.getByRole("button", { name: t("players.detach") }),
      ).toBeEnabled();
      expect(
        screen.getByRole("button", { name: t("players.attach") }),
      ).toBeEnabled();
    },
  );

  it("hides attach/detach controls without group:manage", async () => {
    mockCan = (code: string) => code !== "group:manage";
    routeGet({
      attached: [group({ id: "g1", name: "Admins" })],
      community: [group({ id: "g2", name: "Builders" })],
    });
    renderTab();
    await openPlayers();

    await screen.findByText("Admins");
    expect(
      screen.queryByRole("button", { name: t("players.detach") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("players.attachHeading")),
    ).not.toBeInTheDocument();
  });

  it("names the database when a detach answers 503 database_unavailable (#4010)", async () => {
    routeGet({
      attached: [group({ id: "g1", name: "Admins" })],
      community: [],
    });
    mockApi.delete.mockRejectedValue(
      new ApiError(503, { reason: "database_unavailable" }),
    );
    renderTab();
    await openPlayers();

    fireEvent.click(
      await screen.findByRole("button", { name: t("players.detach") }),
    );
    expect(
      await screen.findByText(t("common.databaseUnavailable")),
    ).toBeInTheDocument();
  });

  it("says that a deleted group is gone and stops offering it (#5714)", async () => {
    routeGet({
      attached: [],
      community: [group({ id: "g2", name: "Builders" })],
    });
    mockApi.put.mockImplementation(() => {
      routeGet({ attached: [], community: [] });
      return Promise.reject(new ApiError(404, { reason: "not_found" }));
    });
    renderTab();
    await openPlayers();
    fireEvent.click(
      await screen.findByRole("button", { name: t("players.attach") }),
    );

    expect(
      await screen.findByText(t("communitySettings.groups.attachmentGone")),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(t("players.attachNoGroups")),
    ).toBeInTheDocument();
    expect(screen.queryByText("Builders")).not.toBeInTheDocument();
  });

  it("routes a 403 on detach through onForbidden (named-permission toast)", async () => {
    routeGet({
      attached: [group({ id: "g1", name: "Admins" })],
      community: [],
    });
    mockApi.delete.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "group:manage" }),
    );
    renderTab();
    await openPlayers();

    fireEvent.click(
      await screen.findByRole("button", { name: t("players.detach") }),
    );
    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "group:manage" }),
      ),
    ).toBeInTheDocument();
  });

  it("links to the community settings' Groups tab (#4777)", async () => {
    routeGet({ attached: [], community: [] });
    renderTab();
    await openPlayers();

    fireEvent.click(
      await screen.findByRole("link", { name: t("players.manageLink") }),
    );
    expect(
      await screen.findByRole("tab", {
        name: t("communitySettings.tab.groups"),
      }),
    ).toHaveAttribute("aria-selected", "true");
  });
});

describe("ServerPlayersTab Sessions view (issue #961)", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
    setAccessToken("tok-1");
    mockCan = () => true;
    mockApi.get.mockReset();
    mockApi.put.mockReset();
    mockApi.delete.mockReset();
  });

  afterEach(() => {
    restoreWs();
    vi.clearAllMocks();
  });

  function session(over: Record<string, unknown> = {}) {
    return {
      id: "sess-1",
      hostname: "survival.relay.example.com",
      player_ip: "1.2.3.4",
      username: "Alice",
      player_uuid: "uuid-1",
      started_at: "2026-06-13T10:00:00Z",
      ended_at: "2026-06-13T10:30:00Z",
      ...over,
    };
  }

  it("renders the sessions heading and table rows when session:read is granted", async () => {
    routeGet({ sessions: [session()] });
    renderTab();
    await openPlayers();

    expect(await screen.findByText(t("sessions.heading"))).toBeInTheDocument();
    expect(
      await screen.findByText("survival.relay.example.com"),
    ).toBeInTheDocument();
    expect(screen.getByText("1.2.3.4")).toBeInTheDocument();
    expect(screen.getByText("Alice")).toBeInTheDocument();
  });

  it("hides the sessions view when session:read is not granted", async () => {
    mockCan = (code: string) => code !== "session:read";
    routeGet({ sessions: [session()] });
    renderTab();
    await openPlayers();

    // Wait for the groups to render, so the tab is settled.
    await screen.findByText(t("players.heading"));
    expect(screen.queryByText(t("sessions.heading"))).not.toBeInTheDocument();
  });

  it("shows the sessions and names the missing permission without group:read (#5709)", async () => {
    mockCan = (code: string) => !code.startsWith("group:");
    routeGet({
      sessions: [session()],
      attachedError: new ApiError(403, {
        reason: "forbidden",
        permission: "group:read",
      }),
    });
    renderTab();
    await openPlayers();

    expect(await screen.findByText("Alice")).toBeInTheDocument();
    expect(screen.getByText(t("players.noRead"))).toBeInTheDocument();
    expect(screen.queryByText(t("players.loadError"))).not.toBeInTheDocument();
    expect(mockApi.get).not.toHaveBeenCalledWith(
      `/api/communities/${CID}/servers/${SID}/groups`,
      expect.anything(),
    );
  });

  it("shows the sessions when the groups cannot be loaded (#5709)", async () => {
    routeGet({
      sessions: [session()],
      attachedError: new ApiError(500, {}),
    });
    renderTab();
    await openPlayers();

    expect(await screen.findByText("Alice")).toBeInTheDocument();
    expect(screen.getByText(t("players.loadError"))).toBeInTheDocument();
  });

  it("shows the empty state when there are no sessions", async () => {
    routeGet({ sessions: [] });
    renderTab();
    await openPlayers();

    expect(await screen.findByText(t("sessions.empty"))).toBeInTheDocument();
  });

  it("keeps Previous on an empty later page and does not say that no sessions are recorded (#5708)", async () => {
    const full = Array.from({ length: 20 }, (_, i) =>
      session({ id: `sess-${i}`, username: `Player${i}` }),
    );
    routeGet({});
    const other = mockApi.get.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    mockApi.get.mockImplementation((path: string) =>
      path.includes("/sessions")
        ? Promise.resolve({ sessions: path.includes("offset=0") ? full : [] })
        : other(path),
    );
    renderTab();
    await openPlayers();
    await screen.findByText("Player0");
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("sessions.next") }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: t("sessions.next") }));

    expect(await screen.findByText(t("sessions.noMore"))).toBeInTheDocument();
    expect(screen.queryByText(t("sessions.empty"))).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("sessions.next") }),
    ).toBeDisabled();
    const previous = screen.getByRole("button", { name: t("sessions.prev") });
    await waitFor(() => expect(previous).toBeEnabled());
    fireEvent.click(previous);
    expect(await screen.findByText("Player0")).toBeInTheDocument();
  });

  it("keeps Previous on a later page that cannot be loaded (#5716)", async () => {
    const full = Array.from({ length: 20 }, (_, i) =>
      session({ id: `sess-${i}`, username: `Player${i}` }),
    );
    routeGet({});
    const other = mockApi.get.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    mockApi.get.mockImplementation((path: string) => {
      if (!path.includes("/sessions")) return other(path);
      return path.includes("offset=0")
        ? Promise.resolve({ sessions: full })
        : Promise.reject(new ApiError(500, {}));
    });
    renderTab();
    await openPlayers();
    await screen.findByText("Player0");
    const next = screen.getByRole("button", { name: t("sessions.next") });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);

    expect(
      await screen.findByText(t("sessions.loadError")),
    ).toBeInTheDocument();
    const previous = screen.getByRole("button", { name: t("sessions.prev") });
    await waitFor(() => expect(previous).toBeEnabled());
    fireEvent.click(previous);
    expect(await screen.findByText("Player0")).toBeInTheDocument();
  });

  it("shows active for a session without an end time", async () => {
    routeGet({ sessions: [session({ ended_at: null })] });
    renderTab();
    await openPlayers();

    expect(await screen.findByText(t("sessions.active"))).toBeInTheDocument();
  });

  it("shows the unknown placeholder for null identity fields", async () => {
    routeGet({
      sessions: [
        session({
          hostname: null,
          player_ip: null,
          username: null,
          started_at: null,
        }),
      ],
    });
    renderTab();
    await openPlayers();

    // Wait for the sessions data, whose hostname, IP and username are all
    // unknown.
    await screen.findByText(t("sessions.col.hostname"));
    const unknowns = screen.getAllByText(t("sessions.valueUnknown"));
    expect(unknowns.length).toBeGreaterThanOrEqual(3);
  });

  it("labels a Java session with a Java source badge (issue #1928)", async () => {
    routeGet({ sessions: [session({ source: "java" })] });
    renderTab();
    await openPlayers();

    expect(
      await screen.findByText(t("sessions.source.java")),
    ).toBeInTheDocument();
  });

  it("labels a Bedrock session honestly as identity-unavailable (issue #1928)", async () => {
    routeGet({ sessions: [session({ source: "bedrock" })] });
    renderTab();
    await openPlayers();

    const badge = await screen.findByText(t("sessions.source.bedrock"));
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveAttribute("title", t("sessions.source.bedrockHint"));
  });

  it("renders no source badge for a legacy unspecified session (issue #1928)", async () => {
    routeGet({ sessions: [session({ source: "unspecified" })] });
    renderTab();
    await openPlayers();

    await screen.findByText(t("sessions.col.hostname"));
    expect(
      screen.queryByText(t("sessions.source.java")),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("sessions.source.bedrock")),
    ).not.toBeInTheDocument();
  });
});
