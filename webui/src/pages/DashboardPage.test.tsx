import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  type NavigateFunction,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  onTestFinished,
  vi,
} from "vitest";
import { ApiError } from "../api/client.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { setLanguage, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { DashboardPage } from "./DashboardPage.tsx";
import { KNOWN } from "./serverState.ts";
import { serversKey } from "./useCommunityEvents.ts";

const CID = "c1";

// The dashboard mounts the live community-events WS; back it with the mock so
// no test opens a real socket.
let restoreWebSocket: () => void;

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return { ...actual, api: mockApi };
});

// A controllable active community + permission resolver per test.
let mockCan: Can = () => true;
vi.mock("../permissions/ActiveCommunityProvider.tsx", () => ({
  useActiveCommunity: () => ({
    communityId: CID,
    setCommunityId: vi.fn(),
    communities: [
      { id: CID, name: "Sakura" },
      { id: "c2", name: "Momiji" },
    ],
  }),
}));
vi.mock("../permissions/useCan.ts", () => ({
  usePermissions: () => ({ status: "loaded", can: mockCan }),
}));

function server(overrides: Record<string, unknown> = {}) {
  return {
    id: "s1",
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
    crash_reason: null,
    crash_detail: null,
    crash_not_restarted: false,
    final_snapshot_refusal: null,
    config: {},
    join_hostname: null,
    bedrock_address: null,
    bedrock_port: null,
    ...overrides,
  };
}

// A lifecycle toast's text: the message, named for the server it is about, in
// either language. A text query reads the message's line breaks as spaces.
function aboutServer(name: string, message: string): string {
  return `${name}: ${message.replaceAll("\n", " ")}`;
}

// A lifecycle control's accessible name, which names its server, in the active
// language.
function actionName(
  action: "start" | "startCrashed" | "stop" | "restart",
  name = "survival",
): string {
  return t(`dashboard.${action}Server`, { name });
}

// The card of the server of that name, or its table row.
function rowOf(name: string): HTMLElement {
  return screen
    .getByRole("link", { name })
    .closest(".server-card, tr") as HTMLElement;
}

// The page derives its community from the URL `:cid`, so mount it under a
// matching route. Default to the member community; pass another cid to exercise
// the not-found state for a community outside the caller's membership.
function renderPage(path = `/communities/${CID}`) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <MemoryRouter initialEntries={[path]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <Routes>
            <Route path="/communities/:cid" element={<DashboardPage />} />
          </Routes>
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { ...result, queryClient };
}

// Drives the router from outside, as Back and the community switcher do.
let navigate: NavigateFunction;
function Navigator() {
  navigate = useNavigate();
  return null;
}

// Surfaces the live URL search string so a test can assert the filter param
// round-trip without reaching into router internals.
function LocationProbe({ onChange }: { onChange: (search: string) => void }) {
  const location = useLocation();
  onChange(location.search);
  return null;
}

beforeEach(() => {
  restoreWebSocket = installMockWebSocket();
  setAccessToken("tok-1");
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockCan = () => true;
  // The view toggle persists in localStorage; start each test from the default.
  localStorage.clear();
});

afterEach(() => {
  restoreWebSocket();
  vi.clearAllMocks();
});

describe("DashboardPage list", () => {
  it("renders server cards with badges, port, worker and the state pill", async () => {
    mockApi.get.mockResolvedValue([server()]);
    renderPage();

    expect(await screen.findByText("survival")).toBeInTheDocument();
    expect(screen.getByText("paper 1.21.6")).toBeInTheDocument();
    expect(screen.getByText(":25565")).toBeInTheDocument();
    // The worker chip is labelled and the id abbreviated: "worker-a" shortens
    // to its leading segment.
    expect(
      screen.getByText(`${t("dashboard.col.worker")}: worker`),
    ).toBeInTheDocument();
    // The state filter is a closed dropdown, so only the server card renders
    // the "running" pill.
    expect(screen.getAllByText(t("dashboard.state.running"))).toHaveLength(1);
  });

  it("shows the server's formatted MOTD under its name, and none without one (#1655)", async () => {
    mockApi.get.mockResolvedValue([
      server({ config: { motd: "§aSakura §lSMP\n§7open daily" } }),
      server({ id: "s2", name: "creative", game_port: 25566 }),
    ]);
    renderPage();

    await screen.findByText("survival");
    const cardOf = (name: string) =>
      screen.getByRole("link", { name }).closest(".server-card") as HTMLElement;
    const card = cardOf("survival");
    const plain = cardOf("creative");
    const lines = Array.from(card.querySelectorAll(".motd .motd-line"));
    expect(lines.map((line) => line.textContent)).toEqual([
      "Sakura SMP",
      "open daily",
    ]);
    const [sakura, smp] = Array.from(lines[0].children) as HTMLElement[];
    expect(sakura.style.color).toBe("#55FF55");
    expect(smp.style.fontWeight).toBe("700");
    expect(plain.querySelector(".motd")).toBeNull();
  });

  it("shows the unknown pill for an unrecognised observed state", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "bogus" })]);
    renderPage();

    expect(
      await screen.findByText(t("dashboard.state.unknown")),
    ).toBeInTheDocument();
  });

  it("renders the no-worker fallback when unassigned", async () => {
    mockApi.get.mockResolvedValue([
      server({ assigned_worker_id: null, observed_state: "stopped" }),
    ]);
    renderPage();

    expect(
      await screen.findByText(t("dashboard.noWorker")),
    ).toBeInTheDocument();
  });

  it("surfaces a load error", async () => {
    mockApi.get.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    renderPage();

    expect(
      await screen.findByText(t("dashboard.loadError")),
    ).toBeInTheDocument();
  });

  it("says a member without server:read has no permission (#5469)", async () => {
    mockApi.get.mockRejectedValue(
      new ApiError(403, { reason: "permission_denied" }),
    );
    renderPage();

    expect(
      await screen.findByText(
        "You do not have permission to view this community's servers.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(t("dashboard.loadError"))).toBeNull();
  });

  it("keeps rendering cached servers when a background refetch fails (#1724)", async () => {
    mockApi.get.mockResolvedValue([server()]);
    const { queryClient } = renderPage();
    await screen.findByText("survival");

    // Simulate a transient API outage: the next background refetch fails.
    mockApi.get.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    await act(() => queryClient.invalidateQueries());
    // The query-state notification lands a task after invalidateQueries
    // settles; flush it so the assertion sees the post-refetch render.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // The cached list stays on screen instead of a full-page error.
    expect(screen.getByText("survival")).toBeInTheDocument();
    expect(
      screen.queryByText(t("dashboard.loadError")),
    ).not.toBeInTheDocument();
  });

  it("recovers to fresh data once a refetch succeeds after a failure (#1724)", async () => {
    mockApi.get.mockResolvedValue([server()]);
    const { queryClient } = renderPage();
    await screen.findByText("survival");

    mockApi.get.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    await act(() => queryClient.invalidateQueries());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // The API comes back: the next refetch replaces the stale list.
    mockApi.get.mockResolvedValue([server({ name: "creative" })]);
    await act(() => queryClient.invalidateQueries());

    expect(await screen.findByText("creative")).toBeInTheDocument();
    expect(
      screen.queryByText(t("dashboard.loadError")),
    ).not.toBeInTheDocument();
  });
});

describe("DashboardPage empty state", () => {
  it("shows the empty CTA linking to the create route", async () => {
    mockApi.get.mockResolvedValue([]);
    renderPage();

    expect(await screen.findByText(t("dashboard.empty"))).toBeInTheDocument();
    const cta = screen.getByRole("link", {
      name: t("dashboard.createServer"),
    });
    expect(cta).toHaveAttribute("href", `/communities/${CID}/servers/new`);
  });

  it("offers no create to a member without server:create (#5999)", async () => {
    mockCan = (code) => code !== "server:create";
    mockApi.get.mockResolvedValue([]);
    renderPage();

    expect(await screen.findByText(t("dashboard.empty"))).toBeInTheDocument();
    expect(
      screen.getByText(t("dashboard.emptyHintNoCreate")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("dashboard.emptyHint")),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: t("dashboard.createServer") }),
    ).not.toBeInTheDocument();
  });
});

describe("DashboardPage community-not-found (#784)", () => {
  it("shows the not-found state for a URL cid outside the membership list", async () => {
    renderPage("/communities/other");

    expect(
      await screen.findByText(t("community.notFound.title")),
    ).toBeInTheDocument();
    expect(screen.getByText(t("community.notFound.body"))).toBeInTheDocument();
    // It must not silently fall back to listing the member community's servers.
    expect(mockApi.get).not.toHaveBeenCalled();
  });
});

describe("DashboardPage permission-gated actions", () => {
  it("renders only the actions the caller may perform", async () => {
    // A running server: stop + restart apply. Permit stop only.
    mockCan = (code) => code === "server:stop";
    mockApi.get.mockResolvedValue([server({ observed_state: "running" })]);
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByRole("button", { name: actionName("stop") }),
    ).toBeInTheDocument();
    // Restart would go in the menu: with nothing left for it, there is none.
    expect(
      screen.queryByRole("button", {
        name: t("dashboard.moreActions", { name: "survival" }),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: actionName("start") }),
    ).not.toBeInTheDocument();
  });

  // A server shows the first action that applies as its button and the rest in
  // a menu, in the cards and in the table. An action that does not apply is not
  // drawn, so no two controls carry the same label: a crashed server's Start
  // reads Restart, and Restart does not apply to it.
  it.each(["cards", "table"] as const)(
    "shows each state's button and menu, and no label twice, in the %s view",
    async (view) => {
      const states = [
        // [name, server, button, held, menu]
        [
          "stopped",
          {
            observed_state: "stopped",
            desired_state: "stopped",
            assigned_worker_id: null,
          },
          "dashboard.start",
          false,
          [],
        ],
        [
          "crashed-then-stopped",
          {
            observed_state: "crashed",
            desired_state: "stopped",
            assigned_worker_id: null,
          },
          "dashboard.startCrashed",
          false,
          [],
        ],
        [
          "running",
          { observed_state: "running" },
          "dashboard.stop",
          false,
          ["dashboard.restart"],
        ],
        [
          "starting",
          { observed_state: "starting" },
          "dashboard.stop",
          false,
          [],
        ],
        [
          "restarting",
          { observed_state: "restarting" },
          "dashboard.stop",
          false,
          [],
        ],
        [
          "crashed-set-to-run",
          { observed_state: "crashed" },
          "dashboard.stop",
          false,
          [],
        ],
        [
          "stopping",
          { observed_state: "stopping", desired_state: "stopped" },
          "dashboard.start",
          true,
          [],
        ],
        [
          "not-yet-released",
          { observed_state: "stopped", desired_state: "stopped" },
          "dashboard.start",
          true,
          ["dashboard.stop"],
        ],
        [
          "creating",
          {
            observed_state: "stopped",
            desired_state: "stopped",
            assigned_worker_id: null,
            creation_incomplete: true,
          },
          "dashboard.start",
          true,
          [],
        ],
      ] as const;
      mockApi.get.mockResolvedValue(
        states.map(([name, fields], i) =>
          server({ id: `s${i}`, name, ...fields }),
        ),
      );
      localStorage.setItem("mcsd.dashboard.viewMode", view);
      renderPage();
      await screen.findByText("creating");

      for (const [name, , button, held, menu] of states) {
        const row = rowOf(name);
        const controls = within(row).getAllByRole("button");
        expect(
          controls.map((control) => control.textContent),
          name,
        ).toEqual(menu.length > 0 ? [t(button), "⋯"] : [t(button)]);
        expect(controls[0].getAttribute("aria-disabled") === "true", name).toBe(
          held,
        );
        if (menu.length > 0) {
          fireEvent.click(controls[1]);
          const items = within(row)
            .getAllByRole("menuitem")
            .map((item) => item.textContent);
          expect(items, name).toEqual(menu.map((key) => t(key)));
          const labels = [controls[0].textContent, ...items];
          expect(new Set(labels).size, name).toBe(labels.length);
          fireEvent.click(controls[1]);
        }
      }
    },
  );
});

describe("DashboardPage lifecycle actions", () => {
  it("starts a stopped server and invalidates the list on settle", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post.mockResolvedValue(server({ observed_state: "starting" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("start") }));

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/s1/start`,
      ),
    );
    // The list refetches after the action settles.
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  // The start that accepts the EULA holds the row's controls while in flight,
  // like any other start.
  it("holds Start while the start that accepts the EULA is in flight", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post
      .mockRejectedValueOnce(new ApiError(409, { reason: "eula_not_accepted" }))
      .mockReturnValueOnce(new Promise(() => {}));
    renderPage();

    await screen.findByText("survival");
    const start = screen.getByRole("button", { name: actionName("start") });
    fireEvent.click(start);
    const accept = await screen.findByRole("button", {
      name: t("serverDetail.eulaDialog.accept"),
    });
    // The refused start has released the controls.
    await waitFor(() => expect(start).not.toHaveAttribute("aria-disabled"));
    fireEvent.click(accept);

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenLastCalledWith(
        `/api/communities/${CID}/servers/s1/start?accept_eula=true`,
      ),
    );
    await waitFor(() => expect(start).toHaveAttribute("aria-disabled", "true"));
  });

  // The optimistic "starting" takes the row out of a "stopped" filter while the
  // start is in flight, and the refusal brings back a new one.
  it.each(["cards", "table"] as const)(
    "asks for the EULA under a filter that the starting server leaves, in the %s view (#5674)",
    async (view) => {
      mockApi.get.mockResolvedValue([
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: null,
        }),
      ]);
      let refuse: () => void = () => {};
      mockApi.post
        .mockReturnValueOnce(
          new Promise((_resolve, reject) => {
            refuse = () =>
              reject(new ApiError(409, { reason: "eula_not_accepted" }));
          }),
        )
        .mockReturnValueOnce(new Promise(() => {}));
      renderPage(`/communities/${CID}?state=stopped`);

      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("button", { name: t(`dashboard.view.${view}`) }),
      );
      fireEvent.click(
        screen.getByRole("button", { name: actionName("start") }),
      );
      await waitFor(() => expect(screen.queryByText("survival")).toBeNull());
      refuse();

      fireEvent.click(
        await screen.findByRole("button", {
          name: t("serverDetail.eulaDialog.accept"),
        }),
      );
      await waitFor(() =>
        expect(mockApi.post).toHaveBeenLastCalledWith(
          `/api/communities/${CID}/servers/s1/start?accept_eula=true`,
        ),
      );
      expect(screen.queryByRole("dialog")).toBeNull();
    },
  );

  describe("the EULA question of a start left behind", () => {
    const stopped = (id: string, name: string) =>
      server({
        id,
        name,
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      });
    const settled = () => new Promise((resolve) => setTimeout(resolve, 5));

    it("is not asked over another community", async () => {
      mockApi.get.mockImplementation((path: string) =>
        Promise.resolve(
          path.includes("/c2/")
            ? [stopped("s2", "creative")]
            : [stopped("s1", "survival")],
        ),
      );
      let refuse: () => void = () => {};
      mockApi.post.mockReturnValue(
        new Promise((_resolve, reject) => {
          refuse = () =>
            reject(new ApiError(409, { reason: "eula_not_accepted" }));
        }),
      );
      render(
        <MemoryRouter initialEntries={[`/communities/${CID}`]}>
          <QueryClientProvider client={new QueryClient()}>
            <ToastProvider>
              <Navigator />
              <Routes>
                <Route path="/communities/:cid" element={<DashboardPage />} />
              </Routes>
            </ToastProvider>
          </QueryClientProvider>
        </MemoryRouter>,
      );
      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("button", { name: actionName("start") }),
      );
      await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
      act(() => void navigate("/communities/c2"));
      await screen.findByText("creative");
      await act(async () => {
        refuse();
        await settled();
      });

      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it.each([
      [
        "a deleted server",
        () => mockApi.get.mockResolvedValue([stopped("s2", "creative")]),
      ],
      [
        "a list that is refused",
        () => mockApi.get.mockRejectedValue(new ApiError(403, {})),
      ],
    ])("goes with %s, and does not come back", async (_label, lose) => {
      const all = [stopped("s1", "survival"), stopped("s2", "creative")];
      mockApi.get.mockResolvedValue(all);
      mockApi.post.mockRejectedValue(
        new ApiError(409, { reason: "eula_not_accepted" }),
      );
      const { queryClient } = renderPage();
      const read = () =>
        act(async () => {
          await queryClient.invalidateQueries({ queryKey: serversKey(CID) });
          await settled();
        });
      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("button", { name: actionName("start") }),
      );
      await screen.findByRole("dialog");

      lose();
      await read();
      expect(screen.queryByRole("dialog")).toBeNull();
      mockApi.get.mockResolvedValue(all);
      await read();
      expect(await screen.findByText("survival")).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });

  // A crashed server's Start reads "Restart".
  const startButton = (observed: string) =>
    screen.getByRole("button", {
      name: actionName(observed === "crashed" ? "startCrashed" : "start"),
    });

  // The API's start guard reads the intent and the assignment, never the
  // observed state: under a stopped intent it accepts a start while no Worker
  // is assigned, and refuses it until the release while one is.
  it.each(KNOWN)(
    "offers Start under a stopped intent with no Worker assigned at %s (#3860)",
    async (observed) => {
      mockApi.get.mockResolvedValue([
        server({
          observed_state: observed,
          desired_state: "stopped",
          assigned_worker_id: null,
        }),
      ]);
      renderPage();

      await screen.findByText("survival");
      const start = startButton(observed);
      expect(start).not.toHaveAttribute("aria-disabled");
      expect(start).not.toHaveAccessibleDescription(
        t("serverDetail.startAwaitsRelease"),
      );
    },
  );

  it.each(KNOWN)(
    "holds Start with the reason while a stopped intent's Worker is assigned at %s (#3860)",
    async (observed) => {
      mockApi.get.mockResolvedValue([
        server({
          observed_state: observed,
          desired_state: "stopped",
          assigned_worker_id: "worker-a",
        }),
      ]);
      renderPage();

      await screen.findByText("survival");
      const start = startButton(observed);
      expect(start).toHaveAttribute("aria-disabled", "true");
      expect(start).toHaveAccessibleDescription(
        t("serverDetail.startAwaitsRelease"),
      );
    },
  );

  // A stop's Worker refused the final snapshot and holds the server, with no
  // bound: Start's reason says so instead of the release wait.
  it.each(["busy", "unavailable"] as const)(
    "names a %s refusal as the held Start's reason (#4057)",
    async (refusal) => {
      mockApi.get.mockResolvedValue([
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: "worker-a",
          final_snapshot_refusal: refusal,
        }),
      ]);
      renderPage();

      await screen.findByText("survival");
      const start = startButton("stopped");
      expect(start).toHaveAttribute("aria-disabled", "true");
      expect(start).toHaveAccessibleDescription(
        t(`serverDetail.held.${refusal}`),
      );
    },
  );

  // Its stop while the Worker is gone releases nothing, so the toast does not
  // tell it to stop again to release it now.
  it("words a held server's offline stop apart from an undelivered one", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
        final_snapshot_refusal: "busy",
      }),
    ]);
    mockApi.post.mockRejectedValue(
      new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "not_connected",
      }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", {
        name: t("dashboard.moreActions", { name: "survival" }),
      }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: actionName("stop") }));

    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.lifecycle.stopHeldWorkerOffline")),
      ),
    ).toBeInTheDocument();
  });

  it("routes a 403 through the permission glue, not a generic toast", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "running" })]);
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "server:stop" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("stop") }));

    expect(
      await screen.findByText(
        aboutServer(
          "survival",
          t("permissions.deniedNamed", { permission: "server:stop" }),
        ),
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(aboutServer("survival", t("dashboard.actionFailed"))),
    ).not.toBeInTheDocument();
  });

  it("gives a 409 the state-changed treatment and refetches", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "running" })]);
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "transition_conflict" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("stop") }));

    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.stateChanged")),
      ),
    ).toBeInTheDocument();
    await waitFor(() => expect(mockApi.get).toHaveBeenCalledTimes(2));
  });

  it("surfaces a specific message for a 409 port_conflict start failure", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "port_conflict" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("start") }));

    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.lifecycle.portConflict")),
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(aboutServer("survival", t("dashboard.stateChanged"))),
    ).not.toBeInTheDocument();
  });

  it("surfaces a specific message for a 409 image_missing start failure", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "image_missing" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("start") }));

    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.lifecycle.imageMissing")),
      ),
    ).toBeInTheDocument();
  });

  // A symlinked or oversized server.properties: the user is told to restore a
  // regular file, not left with the generic state-changed toast.
  it("surfaces a specific message for a 409 server_properties_unreadable start failure", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_properties_unreadable" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("start") }));

    expect(
      await screen.findByText(
        aboutServer(
          "survival",
          t("dashboard.lifecycle.serverPropertiesUnreadable"),
        ),
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(aboutServer("survival", t("dashboard.stateChanged"))),
    ).not.toBeInTheDocument();
  });

  it("falls back to a generic toast for other errors", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "running" })]);
    mockApi.post.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: actionName("stop") }));

    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.actionFailed")),
      ),
    ).toBeInTheDocument();
  });

  // A drained server keeps running under a stopped intent until stopped; the
  // API's stop converges it now while a Worker is still assigned, and 409s once
  // none is.
  it("offers Stop under a stopped intent exactly while a worker is assigned", async () => {
    mockApi.get.mockResolvedValue([
      server({
        id: "s1",
        name: "alpha",
        observed_state: "running",
        desired_state: "stopped",
      }),
      server({
        id: "s2",
        name: "bravo",
        observed_state: "running",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    renderPage();

    await screen.findByText("alpha");
    // alpha's Stop is in its menu, beside the held Start.
    fireEvent.click(
      within(rowOf("alpha")).getByRole("button", {
        name: t("dashboard.moreActions", { name: "alpha" }),
      }),
    );
    expect(
      within(rowOf("alpha")).getByRole("menuitem", {
        name: actionName("stop", "alpha"),
      }),
    ).toBeEnabled();
    // bravo offers no Stop, and so no menu.
    expect(
      within(rowOf("bravo"))
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual([t("dashboard.start")]);
  });

  // The API restarts only under a running intent and refuses a stopped one (409
  // invalid_transition) even while the process still runs.
  it("offers Restart only under a running intent with a worker assigned", async () => {
    mockApi.get.mockResolvedValue([
      server({
        id: "s1",
        name: "alpha",
        observed_state: "running",
        desired_state: "stopped",
      }),
      server({
        id: "s2",
        name: "bravo",
        observed_state: "running",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
      server({ id: "s3", name: "charlie", observed_state: "running" }),
      server({
        id: "s4",
        name: "delta",
        observed_state: "running",
        assigned_worker_id: null,
      }),
    ]);
    renderPage();

    await screen.findByText("alpha");
    const restartIn = (name: string) => {
      const row = rowOf(name);
      const menu = within(row).queryByRole("button", {
        name: t("dashboard.moreActions", { name }),
      });
      if (menu !== null) {
        fireEvent.click(menu);
      }
      return within(row).queryByRole("menuitem", {
        name: actionName("restart", name),
      });
    };
    // delta: the API also refuses a restart with no Worker assigned.
    for (const name of ["alpha", "bravo", "delta"]) {
      expect(restartIn(name)).toBeNull();
    }
    expect(restartIn("charlie")).toBeEnabled();
  });

  it("drives only the clicked row through the optimistic lifecycle", async () => {
    // The transition state machine itself is covered in
    // useLifecycleMutation.test.tsx; this pins the dashboard's wiring: the row's
    // own server id and list cache, the live status frame landing in that same
    // cache, its buttons held while in flight, and its toast receiving the verb
    // (worker_busy reads differently for stop).
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "alpha" }),
      server({ id: "s2", name: "bravo" }),
    ]);
    let rejectPost!: (err: unknown) => void;
    mockApi.post.mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectPost = reject;
      }),
    );
    const { queryClient } = renderPage();

    const alpha = (await screen.findByText("alpha")).closest(
      ".server-card",
    ) as HTMLElement;
    const bravo = screen
      .getByText("bravo")
      .closest(".server-card") as HTMLElement;
    const bravoStop = within(bravo).getByRole("button", {
      name: actionName("stop", "bravo"),
    });
    fireEvent.click(bravoStop);

    expect(
      await within(bravo).findByText(t("dashboard.state.stopping")),
    ).toBeInTheDocument();
    expect(mockApi.post).toHaveBeenCalledWith(
      `/api/communities/${CID}/servers/s2/stop`,
    );
    // The pill reads the in-flight verb, so pin the list-cache write directly.
    expect(
      queryClient
        .getQueryData<{ id: string; observed_state: string }[]>(serversKey(CID))
        ?.map((s) => s.observed_state),
    ).toEqual(["running", "stopping"]);
    expect(bravoStop).toHaveAttribute("aria-disabled", "true");
    expect(within(alpha).getByText(t("dashboard.state.running"))).toBeVisible();
    expect(
      within(alpha).getByRole("button", { name: actionName("stop", "alpha") }),
    ).not.toHaveAttribute("aria-disabled");

    // bravo crashes mid-flight: stop applies again, but the open request still
    // holds its buttons.
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message({
        stream: "status",
        ts: "t",
        payload: { state: "crashed", detail: "" },
        server_id: "s2",
      });
    });
    expect(bravoStop).toHaveAttribute("aria-disabled", "true");

    // Hang the settle refetch so the pill below is the cache, not a reload.
    mockApi.get.mockReturnValue(new Promise(() => {}));
    act(() => rejectPost(new ApiError(409, { reason: "worker_busy" })));

    expect(
      await screen.findByText(
        aboutServer("bravo", t("dashboard.lifecycle.stopPending")),
      ),
    ).toBeInTheDocument();
    // The failed stop does not roll the newer crash back to "running".
    expect(within(bravo).getByText(t("dashboard.state.crashed"))).toBeVisible();
    expect(bravoStop).not.toHaveAttribute("aria-disabled");
  });
});

// A server's button and its menu (WEBUI_SPEC.md 6.2).
describe("DashboardPage server actions", () => {
  afterEach(() => {
    act(() => setLanguage("en"));
  });

  // Tab reaches the button, then the menu button. Enter, Space or ArrowDown
  // opens the menu on its first item, and Escape closes it onto the menu
  // button. After each action the focus is on a control of the same row: a
  // Start that turns into Stop is the same element, it stays while its request
  // is in flight, and when the menu button goes, the row's button takes the
  // focus.
  it.each(["cards", "table"] as const)(
    "runs from the keyboard and keeps the focus in the row, in the %s view",
    async (view) => {
      mockApi.get
        .mockResolvedValueOnce([
          server({
            observed_state: "stopped",
            desired_state: "stopped",
            assigned_worker_id: null,
          }),
        ])
        .mockResolvedValue([server({ observed_state: "running" })]);
      // The start lands when the test says so. The restart stays in flight,
      // so the row stays restarting.
      let land = () => {};
      mockApi.post
        .mockReturnValueOnce(
          new Promise((resolve) => {
            land = () => resolve({});
          }),
        )
        .mockReturnValueOnce(new Promise(() => {}));
      localStorage.setItem("mcsd.dashboard.viewMode", view);
      const { queryClient } = renderPage();

      const button = await screen.findByRole("button", {
        name: actionName("start"),
      });
      act(() => MockWebSocket.last().open());
      button.focus();
      // Enter on a button clicks it, with no click count.
      fireEvent.click(button, { detail: 0 });
      await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
      // The new intent arrives before the server is placed, and nothing
      // applies to a server starting with no Worker.
      act(() =>
        MockWebSocket.last().message({
          stream: "status",
          ts: "t",
          payload: { desired_state: "running" },
          server_id: "s1",
        }),
      );
      expect(
        queryClient.getQueryData<{ desired_state: string }[]>(
          serversKey(CID),
        )?.[0].desired_state,
      ).toBe("running");
      // The query cache notifies its observers on the next task.
      await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
      expect(button).toHaveFocus();
      land();
      await waitFor(() =>
        expect(button).toHaveAccessibleName(actionName("stop")),
      );
      expect(button).toHaveFocus();

      const menu = within(rowOf("survival")).getByRole("button", {
        name: t("dashboard.moreActions", { name: "survival" }),
      });
      expect(
        button.compareDocumentPosition(menu) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      for (const key of ["Enter", " ", "ArrowDown"]) {
        menu.focus();
        fireEvent.keyDown(menu, { key });
        const restart = screen.getByRole("menuitem", {
          name: actionName("restart"),
        });
        expect(restart).toHaveFocus();
        fireEvent.keyDown(restart, { key: "Escape" });
        expect(screen.queryByRole("menu")).not.toBeInTheDocument();
        expect(menu).toHaveFocus();
      }

      fireEvent.keyDown(menu, { key: "Enter" });
      fireEvent.keyDown(
        screen.getByRole("menuitem", { name: actionName("restart") }),
        { key: "Enter" },
      );
      await waitFor(() =>
        expect(mockApi.post).toHaveBeenLastCalledWith(
          `/api/communities/${CID}/servers/s1/restart`,
        ),
      );
      // Restarting, the server offers Stop alone, and the menu button goes.
      await waitFor(() => expect(menu).not.toBeInTheDocument());
      expect(button).toHaveFocus();
    },
  );

  it.each(["en", "ja"] as const)(
    "names each control for its action and its server, and gives a held Start its reason (%s)",
    async (language) => {
      setLanguage(language);
      mockApi.get.mockResolvedValue([
        server({ id: "s1", name: "survival" }),
        server({
          id: "s2",
          name: "creative",
          observed_state: "stopped",
          desired_state: "stopped",
        }),
      ]);
      renderPage();
      await screen.findByText("creative");

      for (const [name, buttonLabel, menuLabel] of [
        ["survival", "dashboard.stop", "dashboard.restart"],
        ["creative", "dashboard.start", "dashboard.stop"],
      ] as const) {
        const row = rowOf(name);
        const [button, menu] = within(row).getAllByRole("button");
        expect(button).toHaveAccessibleName(
          expect.stringContaining(t(buttonLabel)),
        );
        expect(button).toHaveAccessibleName(expect.stringContaining(name));
        expect(menu).toHaveAccessibleName(t("dashboard.moreActions", { name }));
        expect(menu).toHaveAccessibleName(expect.stringContaining(name));
        expect(menu).toHaveAttribute("aria-haspopup", "menu");
        expect(menu).toHaveAttribute("aria-expanded", "false");
        fireEvent.click(menu);
        expect(menu).toHaveAttribute("aria-expanded", "true");
        const item = within(row).getByRole("menuitem");
        expect(item).toHaveAccessibleName(
          expect.stringContaining(t(menuLabel)),
        );
        expect(item).toHaveAccessibleName(expect.stringContaining(name));
        fireEvent.click(menu);
      }
      // The held Start's reason is its description, from text in the page and
      // not only a tooltip.
      const start = within(rowOf("creative")).getAllByRole("button")[0];
      const reason = t("serverDetail.startAwaitsRelease");
      expect(start).toHaveAccessibleDescription(reason);
      expect(
        document.getElementById(start.getAttribute("aria-describedby") ?? ""),
      ).toHaveTextContent(reason);
    },
  );

  // The button under the pointer turns from Start into Stop once the start
  // lands. A second activation that soon after the first sends nothing.
  it.each([
    ["a double click", false],
    ["Enter pressed twice, the second once the start has landed", true],
  ])("sends one start and no stop for %s on Start", async (_label, landed) => {
    vi.useFakeTimers({ toFake: ["Date"] });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    mockApi.get
      .mockResolvedValueOnce([
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: null,
        }),
      ])
      .mockResolvedValue([server({ observed_state: "running" })]);
    mockApi.post.mockResolvedValue({});
    renderPage();

    const button = await screen.findByRole("button", {
      name: new RegExp(`^${t("dashboard.start")}`),
    });
    fireEvent.click(button, { detail: landed ? 0 : 1 });
    if (landed) {
      await waitFor(() =>
        expect(button).toHaveTextContent(t("dashboard.stop")),
      );
      vi.setSystemTime(Date.now() + 300);
    }
    fireEvent.click(button, { detail: landed ? 0 : 2 });

    // The start has landed, and the list has been read again.
    await waitFor(() =>
      expect(mockApi.get.mock.calls.length).toBeGreaterThanOrEqual(2),
    );
    expect(mockApi.post.mock.calls).toEqual([
      [`/api/communities/${CID}/servers/s1/start`],
    ]);
  });

  // Restart from the menu leaves Stop alone, and the focus moves to it when the
  // menu button goes: a second Enter there is dropped as on the button itself.
  it("sends one restart and no stop for Enter pressed again after Restart from the menu", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    mockApi.get
      .mockResolvedValueOnce([server({ observed_state: "running" })])
      .mockResolvedValue([server({ observed_state: "restarting" })]);
    mockApi.post.mockResolvedValue({});
    renderPage();

    const menu = await screen.findByRole("button", {
      name: t("dashboard.moreActions", { name: "survival" }),
    });
    const button = screen.getByRole("button", { name: actionName("stop") });
    menu.focus();
    fireEvent.keyDown(menu, { key: "Enter" });
    fireEvent.keyDown(
      screen.getByRole("menuitem", { name: actionName("restart") }),
      { key: "Enter" },
    );
    await waitFor(() => expect(menu).not.toBeInTheDocument());
    // The restart has landed, and Stop is available again.
    await waitFor(() => expect(button).not.toHaveAttribute("aria-disabled"));
    expect(button).toHaveFocus();
    vi.setSystemTime(Date.now() + 300);
    fireEvent.click(button, { detail: 0 });

    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(mockApi.post.mock.calls).toEqual([
      [`/api/communities/${CID}/servers/s1/restart`],
    ]);
  });

  // A menu item's click closes the menu under the pointer, and the rest of a
  // double or triple click lands on what lay under the item: in the table, the
  // button of the row below. It is dropped, and the next click gets through.
  it("sends nothing for the rest of a triple click on a menu item, and lets the next click through", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival" }),
      server({
        id: "s2",
        name: "lobby",
        observed_state: "crashed",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post.mockReturnValue(new Promise(() => {}));
    localStorage.setItem("mcsd.dashboard.viewMode", "table");
    renderPage();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("dashboard.moreActions", { name: "survival" }),
      }),
      { detail: 1 },
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: actionName("restart") }),
      { detail: 1 },
    );
    const below = screen.getByRole("button", {
      name: actionName("startCrashed", "lobby"),
    });
    fireEvent.click(below, { detail: 2 });
    fireEvent.dblClick(below, { detail: 2 });
    fireEvent.click(below, { detail: 3 });

    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(mockApi.post.mock.calls).toEqual([
      [`/api/communities/${CID}/servers/s1/restart`],
    ]);
    fireEvent.click(below, { detail: 1 });
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenLastCalledWith(
        `/api/communities/${CID}/servers/s2/start`,
      ),
    );
  });
});

// Several rows can fail at once, so a lifecycle toast names its server, and the
// same failure collapses only per server (WEBUI_SPEC.md 6.2 / 7.4).
describe("DashboardPage lifecycle toasts", () => {
  afterEach(() => {
    act(() => setLanguage("en"));
  });

  function card(name: string): HTMLElement {
    return screen.getByText(name).closest(".server-card") as HTMLElement;
  }

  function stopIn(row: HTMLElement): HTMLElement {
    const name = within(row).getByRole("link").textContent ?? "";
    return within(row).getByRole("button", { name: actionName("stop", name) });
  }

  it.each(["en", "ja"] as const)(
    "gives two servers failing alike a toast each, naming its server (%s)",
    async (language) => {
      setLanguage(language);
      mockApi.get.mockResolvedValue([
        server({ id: "s1", name: "alpha" }),
        server({ id: "s2", name: "bravo" }),
      ]);
      mockApi.post.mockRejectedValue(
        new ApiError(500, { reason: "internal_error" }),
      );
      renderPage();

      await screen.findByText("alpha");
      fireEvent.click(stopIn(card("alpha")));
      fireEvent.click(stopIn(card("bravo")));

      const message = t("dashboard.actionFailed");
      expect(
        await screen.findByText(aboutServer("alpha", message)),
      ).toBeInTheDocument();
      expect(
        await screen.findByText(aboutServer("bravo", message)),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("alert")).toHaveLength(2);
      expect(
        screen.queryByText(t("common.toastRepeated", { count: 2 })),
      ).not.toBeInTheDocument();
    },
  );

  it.each(["en", "ja"] as const)(
    "collapses the same failure on one server, with a count (%s)",
    async (language) => {
      vi.useFakeTimers({ toFake: ["Date"] });
      onTestFinished(() => {
        vi.useRealTimers();
      });
      setLanguage(language);
      mockApi.get.mockResolvedValue([
        server({ id: "s1", name: "alpha" }),
        server({ id: "s2", name: "bravo" }),
      ]);
      mockApi.post.mockRejectedValue(
        new ApiError(500, { reason: "internal_error" }),
      );
      renderPage();

      await screen.findByText("alpha");
      const message = aboutServer("alpha", t("dashboard.actionFailed"));
      fireEvent.click(stopIn(card("alpha")));
      await screen.findByText(message);
      await waitFor(() =>
        expect(stopIn(card("alpha"))).not.toHaveAttribute("aria-disabled"),
      );
      // A second activation that soon after the first is dropped.
      vi.setSystemTime(Date.now() + 1000);
      fireEvent.click(stopIn(card("alpha")));

      const toast = (await screen.findByText(message)).closest(
        ".toast",
      ) as HTMLElement;
      expect(
        await within(toast).findByText(t("common.toastRepeated", { count: 2 })),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("alert")).toHaveLength(1);
    },
  );

  // Server names are not unique, so the collapse goes by the server's id, not
  // by the name in the text.
  it("keeps the same failure on two servers of the same name apart", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival" }),
      server({ id: "s2", name: "survival" }),
    ]);
    mockApi.post.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    renderPage();

    await screen.findAllByText("survival");
    for (const button of screen.getAllByRole("button", {
      name: actionName("stop"),
    })) {
      fireEvent.click(button);
    }

    const message = aboutServer("survival", t("dashboard.actionFailed"));
    await waitFor(() => expect(screen.getAllByText(message)).toHaveLength(2));
    expect(
      screen.queryByText(t("common.toastRepeated", { count: 2 })),
    ).not.toBeInTheDocument();
  });

  it("names the server when the start after accepting the EULA fails", async () => {
    mockApi.get.mockResolvedValue([
      server({
        id: "s1",
        name: "alpha",
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post
      .mockRejectedValueOnce(new ApiError(409, { reason: "eula_not_accepted" }))
      .mockRejectedValueOnce(new ApiError(500, { reason: "internal_error" }));
    renderPage();

    await screen.findByText("alpha");
    fireEvent.click(
      screen.getByRole("button", { name: actionName("start", "alpha") }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.eulaDialog.accept"),
      }),
    );

    expect(
      await screen.findByText(
        aboutServer("alpha", t("dashboard.actionFailed")),
      ),
    ).toBeInTheDocument();
  });

  it("names the server when the start after accepting the EULA is denied", async () => {
    mockApi.get.mockResolvedValue([
      server({
        id: "s1",
        name: "alpha",
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post
      .mockRejectedValueOnce(new ApiError(409, { reason: "eula_not_accepted" }))
      .mockRejectedValueOnce(
        new ApiError(403, { reason: "forbidden", permission: "server:start" }),
      );
    renderPage();

    await screen.findByText("alpha");
    fireEvent.click(
      screen.getByRole("button", { name: actionName("start", "alpha") }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.eulaDialog.accept"),
      }),
    );

    expect(
      await screen.findByText(
        aboutServer(
          "alpha",
          t("permissions.deniedNamed", { permission: "server:start" }),
        ),
      ),
    ).toBeInTheDocument();
  });
});

describe("DashboardPage when access to the servers is lost (#5510)", () => {
  // The dashboard with its list and socket up. `read` reads the list again, as
  // a window focus does.
  async function renderLive() {
    mockApi.get.mockResolvedValue([server()]);
    const { queryClient } = renderPage();
    await screen.findByText("survival");
    act(() => MockWebSocket.last().open());
    const read = () =>
      act(() => queryClient.invalidateQueries({ queryKey: serversKey(CID) }));
    return { read };
  }
  const refuse = (status = 403) =>
    mockApi.get.mockRejectedValue(new ApiError(status, {}));

  it.each([403, 404])(
    "does not bring the list back on a failed read after a %i",
    async (status) => {
      const { read } = await renderLive();
      refuse(status);
      await read();
      await waitFor(() => expect(screen.queryByText("survival")).toBeNull());

      refuse(500);
      await read();
      expect(
        await screen.findByText(t("dashboard.loadError")),
      ).toBeInTheDocument();
      expect(screen.queryByText("survival")).toBeNull();
    },
  );

  it("opens the socket again when the list still reads after a 4403 close", async () => {
    await renderLive();
    const lost = MockWebSocket.last();
    act(() => lost.serverClose(4403));

    await waitFor(() => expect(MockWebSocket.last()).not.toBe(lost));
    expect(await screen.findByText("survival")).toBeInTheDocument();
  });

  it("does not bring the list back on a status frame after a 403", async () => {
    const { read } = await renderLive();
    refuse();
    await read();
    await screen.findByText(t("dashboard.noRead"));

    await act(async () => {
      MockWebSocket.last().message({
        stream: "status",
        ts: "t",
        payload: { state: "stopped", detail: "" },
        server_id: "s1",
      });
      await new Promise((resolve) => setTimeout(resolve, 5));
    });
    expect(screen.getByText(t("dashboard.noRead"))).toBeInTheDocument();
    expect(screen.queryByText("survival")).toBeNull();
  });

  it.each<[string, () => void]>([
    ["a 403 on the list", () => {}],
    ["a 4403 close", () => MockWebSocket.last().serverClose(4403)],
  ])(
    "opens the socket again once the list reads after %s",
    async (_name, lose) => {
      const { read } = await renderLive();
      refuse();
      act(lose);
      await read();
      await screen.findByText(t("dashboard.noRead"));
      const lost = MockWebSocket.last();

      mockApi.get.mockResolvedValue([server()]);
      await read();
      await screen.findByText("survival");
      expect(MockWebSocket.last()).not.toBe(lost);
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message({
          stream: "status",
          ts: "t",
          payload: { state: "crashed", detail: "" },
          server_id: "s1",
        });
      });
      expect(
        await screen.findByText(t("dashboard.state.crashed")),
      ).toBeInTheDocument();
    },
  );
});

describe("DashboardPage live status", () => {
  it("patches a card's pill from a status event without a refetch", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "stopped" })]);
    renderPage();

    await screen.findByText("survival");
    // Only the server card renders the state pill (the filter is a dropdown).
    expect(screen.getAllByText(t("dashboard.state.stopped"))).toHaveLength(1);

    const socket = MockWebSocket.last();
    socket.open();
    socket.message({
      stream: "status",
      ts: "t",
      payload: { state: "running", detail: "" },
      server_id: "s1",
    });

    // After the status event, the server pill changes to "running".
    await waitFor(() =>
      expect(screen.getAllByText(t("dashboard.state.running"))).toHaveLength(1),
    );
    // No second list fetch: the cache was patched in place.
    expect(mockApi.get).toHaveBeenCalledTimes(1);
  });

  // The server is started from another tab, then crashes. The card learns the
  // new intent from the stream, so it offers the running/crashed actions
  // without a reload.
  it("follows an intent changed elsewhere when the server then crashes", async () => {
    mockApi.get.mockResolvedValue([
      server({ observed_state: "stopped", desired_state: "stopped" }),
    ]);
    renderPage();
    await screen.findByText("survival");

    act(() => {
      const socket = MockWebSocket.last();
      socket.open();
      socket.message({
        stream: "status",
        ts: "t",
        payload: { desired_state: "running" },
        server_id: "s1",
      });
      socket.message({
        stream: "status",
        ts: "t",
        payload: { state: "crashed", detail: "", reason: "" },
        server_id: "s1",
      });
    });

    // The query cache notifies its observers asynchronously.
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: actionName("stop") }),
      ).not.toHaveAttribute("aria-disabled"),
    );
    // Start and Restart do not apply to a crash under a running intent.
    expect(within(rowOf("survival")).getAllByRole("button")).toHaveLength(1);
    // Patched in place: no second list fetch.
    expect(mockApi.get).toHaveBeenCalledTimes(1);
  });

  // The previous stop still holds its Worker, and the API refuses a start until
  // the release (409 transition_conflict): Start is disabled and says why; the
  // release frame frees it without a refetch.
  it("holds Start with the reason until the release frame frees the Worker", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
      }),
    ]);
    renderPage();
    await screen.findByText("survival");

    const start = screen.getByRole("button", { name: actionName("start") });
    expect(start).toHaveAttribute("aria-disabled", "true");
    expect(start).toHaveAccessibleDescription(
      t("serverDetail.startAwaitsRelease"),
    );
    // The reason belongs to Start alone: Stop, in the menu, is offered.
    fireEvent.click(
      screen.getByRole("button", {
        name: t("dashboard.moreActions", { name: "survival" }),
      }),
    );
    const stop = screen.getByRole("menuitem", { name: actionName("stop") });
    expect(stop).not.toHaveAccessibleDescription();
    expect(stop).toBeEnabled();

    act(() => {
      const socket = MockWebSocket.last();
      socket.open();
      socket.message({
        stream: "status",
        ts: "t",
        payload: { assigned_worker_id: null },
        server_id: "s1",
      });
    });

    await waitFor(() => expect(start).not.toHaveAttribute("aria-disabled"));
    expect(start).not.toHaveAccessibleDescription(
      t("serverDetail.startAwaitsRelease"),
    );
    // Released, the server offers no Stop, and so no menu.
    expect(within(rowOf("survival")).getAllByRole("button")).toEqual([start]);
    expect(screen.getByText(t("dashboard.noWorker"))).toBeInTheDocument();
    // Patched in place: no second list fetch.
    expect(mockApi.get).toHaveBeenCalledTimes(1);
  });

  // A server whose creation has not finished cannot start (409
  // creation_incomplete): Start is disabled and says why, and the frame that
  // ends the creation frees it without a refetch.
  it("holds Start with the reason until the creation's end frame frees it", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
        creation_incomplete: true,
      }),
    ]);
    renderPage();
    await screen.findByText("survival");

    const start = screen.getByRole("button", { name: actionName("start") });
    expect(start).toHaveAttribute("aria-disabled", "true");
    const reason = `${t("serverDetail.creationIncomplete.body.lead")}\n${t("serverDetail.creationIncomplete.body.action")}`;
    expect(start).toHaveAccessibleDescription(reason);
    expect(start).toHaveAttribute("title", reason);

    act(() => {
      const socket = MockWebSocket.last();
      socket.open();
      socket.message({
        stream: "status",
        ts: "t",
        payload: { creation_incomplete: false },
        server_id: "s1",
      });
    });

    await waitFor(() => expect(start).not.toHaveAttribute("aria-disabled"));
    expect(start).not.toHaveAccessibleDescription(reason);
    // Patched in place: no second list fetch.
    expect(mockApi.get).toHaveBeenCalledTimes(1);
  });

  // Another member creates a server and deletes one: the dashboard follows the
  // community's server set from the stream, without a reload.
  it("shows a server created and drops one deleted elsewhere", async () => {
    let listed = [server()];
    mockApi.get.mockImplementation(async () => listed);
    renderPage();
    await screen.findByText("survival");
    const socket = MockWebSocket.last();
    act(() => {
      socket.open();
    });

    listed = [server(), server({ id: "s2", name: "creative" })];
    act(() => {
      socket.message({
        stream: "servers",
        ts: "t",
        payload: { change: "created" },
        server_id: "s2",
      });
    });
    expect(await screen.findByText("creative")).toBeInTheDocument();

    listed = [server({ id: "s2", name: "creative" })];
    act(() => {
      socket.message({
        stream: "servers",
        ts: "t",
        payload: { change: "deleted" },
        server_id: "s1",
      });
    });
    await waitFor(() =>
      expect(screen.queryByText("survival")).not.toBeInTheDocument(),
    );
    expect(screen.getByText("creative")).toBeInTheDocument();
  });

  it("shows the live-degraded indicator on WS failure", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "running" })]);
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByText(t("dashboard.liveDegraded")),
    ).not.toBeInTheDocument();

    MockWebSocket.last().fail();
    expect(
      await screen.findByText(t("dashboard.liveDegraded")),
    ).toBeInTheDocument();
  });
});

describe("DashboardPage view toggle (#541)", () => {
  it("defaults to cards and switches to the table view on toggle", async () => {
    mockApi.get.mockResolvedValue([server()]);
    renderPage();

    await screen.findByText("survival");
    // Cards by default: no table role rendered.
    expect(screen.queryByRole("table")).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    // The table view exposes column headers and the same row data.
    expect(
      screen.getByRole("columnheader", { name: /Name/ }),
    ).toBeInTheDocument();
    expect(screen.getByRole("table")).toBeInTheDocument();
  });

  it("persists the chosen view across reloads via localStorage", async () => {
    mockApi.get.mockResolvedValue([server()]);
    const first = renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );
    expect(screen.getByRole("table")).toBeInTheDocument();
    first.unmount();

    // A fresh mount (simulating a reload) restores the table view.
    renderPage();
    await screen.findByText("survival");
    expect(screen.getByRole("table")).toBeInTheDocument();
  });

  it("shows the same servers and data in the table as the cards", async () => {
    mockApi.get.mockResolvedValue([
      server(),
      server({ id: "s2", name: "creative" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    // Both servers, plus the shared row data: state pill, type/version,
    // port, worker.
    expect(screen.getByText("survival")).toBeInTheDocument();
    expect(screen.getByText("creative")).toBeInTheDocument();
    expect(screen.getAllByText(t("dashboard.state.running"))).toHaveLength(2);
    expect(screen.getAllByText("paper 1.21.6")).toHaveLength(2);
    expect(screen.getAllByText("25565")).toHaveLength(2);
    // The worker id is abbreviated to its leading segment.
    expect(screen.getAllByText("worker")).toHaveLength(2);
  });

  it("runs a quick action from the table row", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    mockApi.post.mockResolvedValue(server({ observed_state: "starting" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );
    fireEvent.click(screen.getByRole("button", { name: actionName("start") }));

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/s1/start`,
      ),
    );
  });
});

describe("DashboardPage server addresses (issues #982, #1543)", () => {
  it("table column header is 'Address', not 'Port'", async () => {
    mockApi.get.mockResolvedValue([server()]);
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    expect(screen.getByText(t("dashboard.col.address"))).toBeInTheDocument();
    expect(screen.queryByText(t("dashboard.col.port"))).not.toBeInTheDocument();
  });

  // Display, copy and reset behavior live in ServerAddressBadges.test.tsx; this
  // pins what the page owns: each row hands its own server's addresses to the
  // card and table placements, with the port fallback when relay is off.
  it("wires each server's Java and Bedrock addresses into its card and table row", async () => {
    // Joining needs no permission: a caller with no actions still sees them.
    mockCan = () => false;
    mockApi.get.mockResolvedValue([
      server({
        join_hostname: "survival.relay.example.com",
        game_port: 25565,
        bedrock_address: "play.example.com",
        bedrock_port: 19132,
      }),
      server({ id: "s2", name: "creative", game_port: 25566 }),
    ]);
    renderPage();
    const bedrockName = `${t("dashboard.bedrockLabel")}: play.example.com:19132`;

    const javaBadge = await screen.findByRole("button", {
      name: "survival.relay.example.com",
    });
    expect(javaBadge).toHaveAttribute("class", "badge copyable");
    expect(screen.getByRole("button", { name: bedrockName })).toHaveAttribute(
      "class",
      "badge copyable",
    );
    expect(screen.queryByText(":25565")).not.toBeInTheDocument();
    expect(screen.getByText(":25566").tagName).toBe("SPAN");

    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    expect(
      screen.getByRole("button", { name: "survival.relay.example.com" }),
    ).toHaveAttribute("class", "copyable");
    expect(screen.getByRole("button", { name: bedrockName })).toHaveAttribute(
      "class",
      "copyable",
    );
    expect(screen.queryByText("25565")).not.toBeInTheDocument();
    expect(screen.getByText("25566")).toBeInTheDocument();
  });
});

describe("DashboardPage filter and sort (#1123)", () => {
  it("filters servers by name search", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival" }),
      server({ id: "s2", name: "creative" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByText("creative")).toBeInTheDocument();

    const searchInput = screen.getByPlaceholderText(
      t("dashboard.filter.search"),
    );
    fireEvent.change(searchInput, { target: { value: "surv" } });

    expect(screen.getByText("survival")).toBeInTheDocument();
    expect(screen.queryByText("creative")).not.toBeInTheDocument();
  });

  // Types "さば" into the search and returns the input, with a getter for the
  // URL's `search` param.
  async function typeSearch() {
    mockApi.get.mockResolvedValue([server({ id: "s1", name: "survival" })]);
    let search = "";
    render(
      <MemoryRouter initialEntries={[`/communities/${CID}`]}>
        <QueryClientProvider
          client={
            new QueryClient({
              defaultOptions: {
                queries: { retry: false },
                mutations: { retry: false },
              },
            })
          }
        >
          <ToastProvider>
            <Routes>
              <Route path="/communities/:cid" element={<DashboardPage />} />
            </Routes>
            <LocationProbe onChange={(s) => (search = s)} />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
    await screen.findByText("survival");
    const input = screen.getByPlaceholderText(t("dashboard.filter.search"));
    fireEvent.change(input, { target: { value: "さば" } });
    return {
      input,
      searchParam: () => new URLSearchParams(search).get("search"),
    };
  }

  it("commits the search to the URL on Enter", async () => {
    const { input, searchParam } = await typeSearch();

    fireEvent.keyDown(input, { key: "Enter" });

    expect(searchParam()).toBe("さば");
  });

  // An Enter that confirms an IME conversion is the IME's, so the half-typed
  // search is not committed to the URL.
  it.each([{ isComposing: true }, { keyCode: 229 }])(
    "leaves a search Enter the IME is composing with to it (%o)",
    async (composing) => {
      const { input, searchParam } = await typeSearch();

      const notPrevented = fireEvent.keyDown(input, {
        key: "Enter",
        ...composing,
      });

      expect(searchParam()).toBeNull();
      expect(notPrevented).toBe(true);
    },
  );

  it("filters servers by state bucket selection", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
      server({
        id: "s2",
        name: "creative",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByText("creative")).toBeInTheDocument();

    // Open the state dropdown and check the "Running" bucket.
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.running"),
      }),
    );

    expect(screen.getByText("survival")).toBeInTheDocument();
    expect(screen.queryByText("creative")).not.toBeInTheDocument();
  });

  it("its bucket covers a server in an unknown observed state (#2239)", async () => {
    // `unknown` folds into the `other` bucket, so an active filter does not
    // hide an unknown server for good.
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
      server({ id: "s2", name: "mystery", observed_state: "bogus" }),
    ]);
    renderPage();

    await screen.findByText("mystery");

    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.other"),
      }),
    );

    // Only the unknown-state server survives the `other` filter.
    expect(screen.getByText("mystery")).toBeInTheDocument();
    expect(screen.queryByText("survival")).not.toBeInTheDocument();
  });

  it("shows the selected-bucket count badge only when at least one is picked", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    const trigger = screen.getByRole("button", {
      name: t("dashboard.filter.state"),
    });
    // No badge while nothing is selected.
    expect(trigger).not.toHaveTextContent("1");

    fireEvent.click(trigger);
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.running"),
      }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.stopped"),
      }),
    );
    // Two buckets selected → badge reads "2".
    expect(trigger).toHaveTextContent("2");

    // Clear resets the selection and hides the badge again.
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.clear") }),
    );
    expect(trigger).not.toHaveTextContent("2");
  });

  it("keeps the focus on Clear, which its use disables (#6199)", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    const running = screen.getByRole("checkbox", {
      name: t("dashboard.filter.bucket.running"),
    });
    fireEvent.click(running);
    const clear = screen.getByRole("button", {
      name: t("dashboard.filter.clear"),
    });
    expect(clear).not.toBeDisabled();

    act(() => clear.focus());
    fireEvent.click(clear);

    await waitFor(() => expect(running).not.toBeChecked());
    // The browser takes the focus off a natively disabled control.
    expect(clear).toHaveFocus();
    expect(clear).toHaveAttribute("aria-disabled", "true");
    expect(clear).toBeEnabled();
  });

  it("folds the selected-bucket count into the trigger's accessible name (#2668)", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    // Zero selected: the plain state label, no count in the accessible name.
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.running"),
      }),
    );

    // One selected: the count is announced through the accessible name, and the
    // plain (countless) name no longer matches.
    await act(async () => {});
    expect(
      screen.getByRole("button", {
        name: t("dashboard.filter.stateCount", { count: 1 }),
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("dashboard.filter.state") }),
    ).not.toBeInTheDocument();
  });

  it("ignores a stale non-bucket state token in the URL param (#2668)", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
      server({
        id: "s2",
        name: "creative",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    // `state=starting` is a raw state name, not a bucket key.
    const { container } = renderPage(`/communities/${CID}?state=starting`);

    await screen.findByText("survival");
    // The unrecognised token hides nothing…
    expect(screen.getByText("creative")).toBeInTheDocument();
    // …and contributes nothing to the badge count.
    const trigger = container.querySelector(".filter-state-trigger");
    expect(trigger).not.toHaveTextContent("1");
  });

  it("counts and filters on only the valid tokens when the param mixes valid and stale (#2668)", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
      server({
        id: "s2",
        name: "creative",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    const { container } = renderPage(
      `/communities/${CID}?state=running,starting`,
    );

    await screen.findByText("survival");
    // The valid `running` bucket still filters; stopped `creative` is hidden.
    expect(screen.queryByText("creative")).not.toBeInTheDocument();
    // Only the one valid bucket is counted, not the stale token.
    const trigger = container.querySelector(".filter-state-trigger");
    expect(trigger).toHaveTextContent("1");
    expect(trigger).not.toHaveTextContent("2");
  });

  it("round-trips the selected buckets through the state URL param", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
    ]);
    let search = "";
    render(
      <MemoryRouter initialEntries={[`/communities/${CID}`]}>
        <QueryClientProvider
          client={
            new QueryClient({
              defaultOptions: {
                queries: { retry: false },
                mutations: { retry: false },
              },
            })
          }
        >
          <ToastProvider>
            <Routes>
              <Route path="/communities/:cid" element={<DashboardPage />} />
            </Routes>
            <LocationProbe onChange={(s) => (search = s)} />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.crashed"),
      }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.running"),
      }),
    );

    // The param carries bucket keys in canonical order, not raw states.
    expect(new URLSearchParams(search).get("state")).toBe("running,crashed");
  });

  it("shows the empty-filter message when no servers match", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
    ]);
    renderPage();

    await screen.findByText("survival");

    const searchInput = screen.getByPlaceholderText(
      t("dashboard.filter.search"),
    );
    fireEvent.change(searchInput, { target: { value: "nonexistent" } });

    expect(screen.getByText(t("dashboard.filter.noMatch"))).toBeInTheDocument();
    expect(screen.queryByText("survival")).not.toBeInTheDocument();
  });

  it("sorts servers by name ascending by default", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s2", name: "creative" }),
      server({ id: "s1", name: "survival" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    // Switch to table view to inspect row order.
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    const rows = screen.getAllByRole("row");
    // Row 0 is the header; rows 1+ are data rows.
    expect(rows[1]).toHaveTextContent("creative");
    expect(rows[2]).toHaveTextContent("survival");
  });

  it("clicking a table column header sorts by that field", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
      server({
        id: "s2",
        name: "creative",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    // Click the State column header to sort by state.
    fireEvent.click(screen.getByRole("columnheader", { name: /State/ }));

    const rows = screen.getAllByRole("row");
    // "running" < "stopped" alphabetically, so running first.
    expect(rows[1]).toHaveTextContent("survival");
    expect(rows[2]).toHaveTextContent("creative");
  });

  it("clicking the same column header toggles sort direction", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "alpha" }),
      server({ id: "s2", name: "zulu" }),
    ]);
    renderPage();

    await screen.findByText("alpha");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    // Default is name ascending: alpha first.
    let rows = screen.getAllByRole("row");
    expect(rows[1]).toHaveTextContent("alpha");
    expect(rows[2]).toHaveTextContent("zulu");

    // Click name header to toggle to descending.
    fireEvent.click(screen.getByRole("columnheader", { name: /Name/ }));
    rows = screen.getAllByRole("row");
    expect(rows[1]).toHaveTextContent("zulu");
    expect(rows[2]).toHaveTextContent("alpha");
  });

  it("persists sort preference in localStorage", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "alpha" }),
      server({ id: "s2", name: "zulu" }),
    ]);
    const first = renderPage();

    await screen.findByText("alpha");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );
    // Toggle to descending.
    fireEvent.click(screen.getByRole("columnheader", { name: /Name/ }));
    let rows = screen.getAllByRole("row");
    expect(rows[1]).toHaveTextContent("zulu");
    first.unmount();

    // Remount: sort preference is restored from localStorage.
    renderPage();
    await screen.findByText("alpha");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );
    rows = screen.getAllByRole("row");
    expect(rows[1]).toHaveTextContent("zulu");
    expect(rows[2]).toHaveTextContent("alpha");
  });

  it("card view shows a sort control with the current sort field", async () => {
    mockApi.get.mockResolvedValue([server()]);
    renderPage();

    await screen.findByText("survival");
    // The card view sort control shows the default "Name ▲".
    expect(screen.getByRole("button", { name: /Name.*▲/ })).toBeInTheDocument();
  });

  it("filter and sort work together", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "beta-survival", observed_state: "running" }),
      server({ id: "s2", name: "alpha-creative", observed_state: "running" }),
      server({
        id: "s3",
        name: "gamma-lobby",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    renderPage();

    await screen.findByText("beta-survival");

    // Filter to running only via the state dropdown.
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.running"),
      }),
    );

    // gamma-lobby (stopped) is filtered out.
    expect(screen.queryByText("gamma-lobby")).not.toBeInTheDocument();

    // Switch to table view to check sort order.
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    const rows = screen.getAllByRole("row");
    // Sorted by name ascending: alpha-creative before beta-survival.
    expect(rows[1]).toHaveTextContent("alpha-creative");
    expect(rows[2]).toHaveTextContent("beta-survival");
  });

  it("does not show filter controls when server list is empty", async () => {
    mockApi.get.mockResolvedValue([]);
    renderPage();

    await screen.findByText(t("dashboard.empty"));
    // The filter bar should not render when there are no servers at all.
    expect(
      screen.queryByPlaceholderText(t("dashboard.filter.search")),
    ).not.toBeInTheDocument();
  });

  it("initializes filters from URL query params", async () => {
    mockApi.get.mockResolvedValue([
      server({ id: "s1", name: "survival", observed_state: "running" }),
      server({
        id: "s2",
        name: "creative",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    // Pass search and state filter via URL query params.
    renderPage(`/communities/${CID}?search=surv&state=running`);

    await screen.findByText("survival");
    // The search input should be pre-filled.
    const searchInput = screen.getByPlaceholderText(
      t("dashboard.filter.search"),
    );
    expect(searchInput).toHaveValue("surv");
    // "creative" (stopped) should be hidden by both the name and state filter.
    expect(screen.queryByText("creative")).not.toBeInTheDocument();
  });
});

describe("DashboardPage desired/observed drift (issue #2443)", () => {
  it("marks a drifting row with the same affordance the detail page shows (cards view)", async () => {
    // A failed stop: desired=stopped is committed while the process keeps
    // running, so observed=running. The list must surface the pending intent
    // using the detail page's rule and string.
    mockApi.get.mockResolvedValue([
      server({ observed_state: "running", desired_state: "stopped" }),
    ]);
    renderPage();

    // The state pill still reads "running"; the drift mark rides alongside it.
    expect(await screen.findByText("survival")).toBeInTheDocument();
    expect(screen.getByText(t("dashboard.state.running"))).toBeInTheDocument();
    expect(screen.getByText(t("serverDetail.converging"))).toBeInTheDocument();
  });

  it("does not mark a settled row where desired equals observed (cards view)", async () => {
    mockApi.get.mockResolvedValue([
      server({ observed_state: "running", desired_state: "running" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    // Flush the react-query settle microtask before the negative assertion so a
    // late render cannot re-introduce the mark after the check.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(
      screen.queryByText(t("serverDetail.converging")),
    ).not.toBeInTheDocument();
  });

  it("does not mark a row that crashed under a stopped intent once released, which is at rest (#3285)", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "crashed",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    ]);
    renderPage();

    await screen.findByText("survival");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(
      screen.queryByText(t("serverDetail.converging")),
    ).not.toBeInTheDocument();
  });

  // Until the release the stop is still finishing; the frames carry the
  // release, so the mark cannot go stale.
  it("marks a row at rest under a stopped intent while the stop still holds the Worker (#3818)", async () => {
    mockApi.get.mockResolvedValue([
      server({
        observed_state: "crashed",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
      }),
    ]);
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByText(t("serverDetail.converging"))).toBeInTheDocument();
  });

  // A crash the reconciler leaves alone is not converging: nothing acts on it
  // until the operator stops and starts it. The detail header uses the same
  // rule.
  it.each([
    [true, false],
    [false, true],
  ])(
    "with crash_not_restarted %s, marks a crashed row under a running intent: %s",
    async (notRestarted, marked) => {
      mockApi.get.mockResolvedValue([
        server({
          observed_state: "crashed",
          crash_reason: "forge_install_out_of_memory",
          crash_not_restarted: notRestarted,
        }),
      ]);
      renderPage();

      await screen.findByText("survival");
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(screen.queryByText(t("serverDetail.converging")) !== null).toBe(
        marked,
      );
    },
  );

  it("follows a live crash the reconciler leaves alone until an intent comes after it", async () => {
    mockApi.get.mockResolvedValue([server({ observed_state: "running" })]);
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message({
        stream: "status",
        ts: "t",
        payload: {
          state: "crashed",
          detail: "installer ran out of memory",
          reason: "forge_install_out_of_memory",
        },
        server_id: "s1",
      });
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(
      screen.queryByText(t("serverDetail.converging")),
    ).not.toBeInTheDocument();

    act(() => {
      MockWebSocket.last().message({
        stream: "status",
        ts: "t",
        payload: { desired_state: "running" },
        server_id: "s1",
      });
    });
    expect(
      await screen.findByText(t("serverDetail.converging")),
    ).toBeInTheDocument();
  });

  it("marks a drifting row in the table view too", async () => {
    mockApi.get.mockResolvedValue([
      server({ observed_state: "running", desired_state: "stopped" }),
    ]);
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.view.table") }),
    );

    expect(screen.getByText(t("serverDetail.converging"))).toBeInTheDocument();
  });

  it("keeps the drift mark on a drifting row that passes the observed-state bucket filter", async () => {
    // s1 is drifting toward stopped but still observed running; s2 is settled
    // stopped. Filtering to the OBSERVED bucket (running) must keep s1 visible
    // with its drift mark, and adding the mark must not change which rows pass:
    // the settled stopped server is still filtered out.
    mockApi.get.mockResolvedValue([
      server({
        id: "s1",
        name: "survival",
        observed_state: "running",
        desired_state: "stopped",
      }),
      server({
        id: "s2",
        name: "creative",
        observed_state: "stopped",
        desired_state: "stopped",
      }),
    ]);
    renderPage();

    await screen.findByText("survival");

    fireEvent.click(
      screen.getByRole("button", { name: t("dashboard.filter.state") }),
    );
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: t("dashboard.filter.bucket.running"),
      }),
    );

    expect(screen.getByText("survival")).toBeInTheDocument();
    expect(screen.queryByText("creative")).not.toBeInTheDocument();
    expect(screen.getByText(t("serverDetail.converging"))).toBeInTheDocument();
  });
});
