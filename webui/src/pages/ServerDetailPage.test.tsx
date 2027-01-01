// @vitest-environment jsdom
// Pinned to jsdom: the WAI-ARIA focus-return test relies on jsdom's focus
// handling.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Profiler, useSyncExternalStore } from "react";
import { Route, Routes, useNavigate } from "react-router";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  type MockInstance,
  vi,
} from "vitest";
import { ApiError } from "../api/client.ts";
import { MAX_CONSOLE_LINE_BYTES } from "../api/limits.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { Modal } from "../components/Modal.tsx";
import { ToastProvider } from "../components/Toast.tsx";
import { shortId } from "../format.ts";
import { en } from "../i18n/en.ts";
import {
  getLanguage,
  setLanguage,
  subscribeLanguage,
  t,
} from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import type { Can } from "../permissions/useCan.ts";
import { apiEnumValues } from "../test/apiEnum.ts";
import { meta } from "../test/meta.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { MemoryDataRouter } from "../test/routers.tsx";
import {
  ServerDetailPage,
  serverKey,
  sparklinePoints,
} from "./ServerDetailPage.tsx";
import { KNOWN } from "./serverState.ts";
import { serversKey } from "./useCommunityEvents.ts";

const CID = "c1";
const SID = "s1";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return { ...actual, api: mockApi };
});

// Only `downloadFile` is stubbed (the other detail-page tabs use it); the real
// `saveUrlAs` runs so the export download can be asserted on the anchor it
// synthesises.
const mockDownload = vi.hoisted(() => ({ downloadFile: vi.fn() }));
vi.mock("../api/download.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/download.ts")>(
      "../api/download.ts",
    );
  return { ...actual, ...mockDownload };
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

// Spy on navigate while keeping the real one working: a tab switch drives the
// URL hash, so the navigate must update the location.
const navigateMock = vi.hoisted(() => vi.fn());
vi.mock("react-router", async () => {
  const actual =
    await vi.importActual<typeof import("react-router")>("react-router");
  return {
    ...actual,
    useNavigate: () => {
      const real = actual.useNavigate();
      return (...args: Parameters<typeof real>) => {
        navigateMock(...args);
        return real(...args);
      };
    },
  };
});

function server(overrides: Record<string, unknown> = {}) {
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
    crash_reason: null,
    crash_detail: null,
    crash_not_restarted: false,
    final_snapshot_refusal: null,
    final_snapshot_failure: null,
    final_snapshot_failed_worker_id: null,
    working_set_condition: null,
    config: {},
    slug: "survival",
    join_hostname: null,
    bedrock_address: null,
    bedrock_port: null,
    ...overrides,
  };
}

// A lifecycle toast's text: the message, named for the server it is about, as
// on the dashboard. A text query reads the message's line breaks as spaces.
function aboutServer(name: string, message: string): string {
  return `${name}: ${message.replaceAll("\n", " ")}`;
}

// Route api.get by path: the Settings tab's resource-pack assignment is its own
// endpoint whose contract is `null | ResourcePackAssignmentResponse`, and
// /api/meta is a deployment-facts body, not a server. Everything else falls
// through to the server detail body.
function routeGet(
  opts: {
    srv?: Record<string, unknown>;
    meta?: Parameters<typeof meta>[0];
  } = {},
) {
  const srv = server(opts.srv);
  mockApi.get.mockImplementation((path: string) => {
    if (path.endsWith("/resource-pack")) {
      // "No pack assigned" is a 200 with a null body, not a 404. The assigned
      // state is covered by ServerResourcePackSection.test.tsx.
      return Promise.resolve(null);
    }
    if (path === "/api/meta") {
      return Promise.resolve(meta(opts.meta));
    }
    return Promise.resolve(srv);
  });
}

// Builds the routes anew at a language switch, as `App` does, so the page renders
// again and stays mounted.
function LanguageRoutes() {
  useSyncExternalStore(subscribeLanguage, getLanguage);
  return (
    <Routes>
      <Route
        path="/communities/:cid/servers/:sid"
        element={<ServerDetailPage />}
      />
    </Routes>
  );
}

// The page's commits, which a test reads to count how often it renders.
let pageCommits = 0;

function renderPage(
  path = `/communities/${CID}/servers/${SID}`,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
) {
  const result = render(
    <Profiler
      id="page"
      onRender={() => {
        pageCommits += 1;
      }}
    >
      <MemoryDataRouter initialEntries={[path]}>
        <QueryClientProvider client={queryClient}>
          <ToastProvider>
            <LanguageRoutes />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryDataRouter>
    </Profiler>,
  );
  return { ...result, queryClient };
}

beforeEach(() => {
  setAccessToken("tok-1");
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.put.mockReset();
  mockApi.patch.mockReset();
  mockApi.delete.mockReset();
  mockDownload.downloadFile.mockReset();
  navigateMock.mockReset();
  mockCan = () => true;
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("ServerDetailPage scaffold + header", () => {
  it("renders the header with name, state pill, worker, port and tabs", async () => {
    mockApi.get.mockResolvedValue(server());
    renderPage();

    expect(await screen.findByText("survival")).toBeInTheDocument();
    const pill = screen
      .getAllByText(t("dashboard.state.running"))
      .find((el) => el.className.includes("pill"));
    expect(pill).toBeDefined();
    // The id is abbreviated: "worker-a" shortens to its leading segment.
    expect(
      screen.getByText(`${t("serverDetail.worker")}: worker`),
    ).toBeInTheDocument();
    expect(screen.getByText(":25565")).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: t("serverDetail.tab.overview") }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    ).toBeInTheDocument();
  });

  it("renders the Schedules tab and opens the schedules panel", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/schedules")) {
        return Promise.resolve([]);
      }
      return Promise.resolve(server());
    });
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.schedules") }),
    );
    expect(await screen.findByText(t("schedules.empty"))).toBeInTheDocument();
  });

  it("names the h1 by the server alone, not the status pill (a11y; #647)", async () => {
    mockApi.get.mockResolvedValue(server());
    renderPage();

    const heading = await screen.findByRole("heading", { level: 1 });
    expect(heading).toHaveAccessibleName("survival");
    expect(heading).not.toHaveAccessibleName(/running/i);
  });

  it("carries the full worker id in a hover title (#644)", async () => {
    const fullId = "ad1051a7-1234-5678-9abc-def012345678";
    mockApi.get.mockResolvedValue(server({ assigned_worker_id: fullId }));
    renderPage();

    const chip = await screen.findByText(
      `${t("serverDetail.worker")}: ad1051a7`,
    );
    expect(chip).toHaveAttribute("title", fullId);
  });

  it("labels the stopped-server chip as no worker assigned (#644)", async () => {
    mockApi.get.mockResolvedValue(
      server({ assigned_worker_id: null, observed_state: "stopped" }),
    );
    renderPage();

    expect(
      await screen.findByText(t("serverDetail.noWorker")),
    ).toBeInTheDocument();
  });

  it("shows the converging hint when desired ≠ observed", async () => {
    mockApi.get.mockResolvedValue(
      server({ desired_state: "running", observed_state: "starting" }),
    );
    renderPage();

    expect(
      await screen.findByText(t("serverDetail.converging")),
    ).toBeInTheDocument();
  });

  // Stopping a crashed server ends at (stopped, crashed, released): at rest, so
  // no hint even though the two states differ.
  it("shows no converging hint for a server that crashed under a stopped intent once released (#3285)", async () => {
    mockApi.get.mockResolvedValue(
      server({
        desired_state: "stopped",
        observed_state: "crashed",
        assigned_worker_id: null,
      }),
    );
    renderPage();

    await screen.findByRole("heading", { level: 1 });
    expect(
      screen.queryByText(t("serverDetail.converging")),
    ).not.toBeInTheDocument();
  });

  // Until the release the stop is still finishing. The frames carry the
  // release, so the hint cannot go stale.
  it.each(["stopped", "crashed", "unknown"])(
    "shows the converging hint while the stop still holds the Worker at %s (#3818)",
    async (observed) => {
      mockApi.get.mockResolvedValue(
        server({
          desired_state: "stopped",
          observed_state: observed,
          assigned_worker_id: "worker-a",
        }),
      );
      renderPage();

      expect(
        await screen.findByText(t("serverDetail.converging")),
      ).toBeInTheDocument();
    },
  );

  it("says that the server may not be viewed on a 403, over a cached copy too (#5733)", async () => {
    const refused = new ApiError(403, {
      reason: "forbidden",
      permission: "server:read",
    });
    mockApi.get.mockRejectedValue(refused);
    const { queryClient, unmount } = renderPage();
    expect(
      await screen.findByText(t("serverDetail.noRead")),
    ).toBeInTheDocument();
    expect(screen.queryByText(t("serverDetail.loadError"))).toBeNull();

    unmount();
    queryClient.clear();
    routeGet({});
    renderPage(undefined, queryClient);
    await screen.findByText("survival");
    mockApi.get.mockRejectedValue(refused);
    await act(() => queryClient.invalidateQueries());
    expect(
      await screen.findByText(t("serverDetail.noRead")),
    ).toBeInTheDocument();
    expect(screen.queryByText("survival")).toBeNull();
  });

  it("surfaces a load error", async () => {
    mockApi.get.mockRejectedValue(new ApiError(500, {}));
    renderPage();

    expect(
      await screen.findByText(t("serverDetail.loadError")),
    ).toBeInTheDocument();
  });
});

const CONTENT_TAB_CASES = [
  { serverType: "paper", visible: "plugins", hidden: ["mods"] },
  { serverType: "fabric", visible: "mods", hidden: ["plugins"] },
  { serverType: "forge", visible: "mods", hidden: ["plugins"] },
  { serverType: "neoforge", visible: "mods", hidden: ["plugins"] },
  { serverType: "vanilla", visible: null, hidden: ["plugins", "mods"] },
] as const;

describe("ServerDetailPage loader-aware content tab (#1320)", () => {
  it.each(CONTENT_TAB_CASES)(
    "renders the content tab for a $serverType server",
    async ({ serverType, visible, hidden }) => {
      mockApi.get.mockResolvedValue(server({ server_type: serverType }));
      renderPage();

      await screen.findByRole("tab", { name: t("serverDetail.tab.overview") });
      if (visible !== null) {
        expect(
          screen.getByRole("tab", {
            name: t(`serverDetail.tab.${visible}`),
          }),
        ).toBeInTheDocument();
      }
      for (const tab of hidden) {
        expect(
          screen.queryByRole("tab", {
            name: t(`serverDetail.tab.${tab}`),
          }),
        ).not.toBeInTheDocument();
      }
    },
  );
});

describe("ServerDetailPage page-specific tabs (#514, #1894, #2017, #1898)", () => {
  let restoreWs: () => void;
  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => restoreWs());

  function activeTab(): string | null {
    return (
      screen
        .getAllByRole("tab")
        .find((el) => el.getAttribute("aria-selected") === "true")
        ?.textContent ?? null
    );
  }

  it("deep-links to a tab named by the URL hash", async () => {
    routeGet();
    renderPage(`/communities/${CID}/servers/${SID}#settings`);

    await screen.findByText("survival");
    expect(activeTab()).toBe(t("serverDetail.tab.settings"));
    expect(screen.getByDisplayValue("survival")).toBeInTheDocument();
  });

  it("wraps the plugins tab body in a labelled tabpanel (#1894)", async () => {
    // The panel's id must be the one the tab's aria-controls names.
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/plugins/validate")) {
        return Promise.resolve({
          missing_deps: [],
          missing_catalog_deps: [],
          version_unsatisfied: [],
          conflicts: [],
          mc_mismatch: [],
        });
      }
      if (path.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (path.endsWith("/plugins")) {
        return Promise.resolve({ plugins: [] });
      }
      if (path === "/api/meta") {
        // The plugins tab reads the deployment's Bedrock flag.
        return Promise.resolve(meta());
      }
      return Promise.resolve(server());
    });
    renderPage();
    await screen.findByText("survival");

    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.plugins") }),
    );

    const pluginsTab = screen.getByRole("tab", {
      name: t("serverDetail.tab.plugins"),
    });
    expect(pluginsTab).toHaveAttribute("aria-controls", "sd-panel-plugins");
    const panel = await screen.findByRole("tabpanel");
    expect(panel).toHaveAttribute("id", "sd-panel-plugins");
    expect(panel).toHaveAttribute("aria-labelledby", "sd-tab-plugins");
  });

  it("ArrowRight skips the hidden plugins tab on vanilla servers (#2017)", async () => {
    // Keyboard navigation must cycle only through rendered tabs: selecting the
    // filtered-out plugins tab leaves no tab selected and strands focus.
    // ArrowRight lands on the players tab, which fires both group lists; each
    // is a `GroupResponse[]`, and the catch-all's server object would make the
    // tab's `attachedGroups.map` throw.
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/schedules")) {
        return Promise.resolve([]);
      }
      if (path.endsWith("/groups")) {
        return Promise.resolve([]);
      }
      return Promise.resolve(server({ server_type: "vanilla" }));
    });
    renderPage(`/communities/${CID}/servers/${SID}#schedules`);
    await screen.findByText("survival");

    const schedulesTab = screen.getByRole("tab", {
      name: t("serverDetail.tab.schedules"),
    });
    schedulesTab.focus();
    fireEvent.keyDown(schedulesTab, { key: "ArrowRight" });

    const playersTab = screen.getByRole("tab", {
      name: t("serverDetail.tab.players"),
    });
    expect(playersTab).toHaveFocus();
    expect(playersTab).toHaveAttribute("aria-selected", "true");
  });

  it("a tabpanel whose content has no focusable element is focusable (#1898)", async () => {
    // A read-only user on an empty plugins list gets a panel with no focusable
    // descendant; without tabindex=0 on the panel, activating the tab strands
    // the keyboard user. APG tabs: the panel is focusable when it has no
    // focusable element or its first element with content is not focusable.
    mockCan = (code) => code === "plugin:read";
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/plugins/validate")) {
        return Promise.resolve({
          missing_deps: [],
          missing_catalog_deps: [],
          version_unsatisfied: [],
          conflicts: [],
          mc_mismatch: [],
        });
      }
      if (path.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (path.endsWith("/plugins")) {
        return Promise.resolve({ plugins: [] });
      }
      if (path === "/api/meta") {
        // The plugins tab reads the deployment's Bedrock flag.
        return Promise.resolve(meta());
      }
      return Promise.resolve(server());
    });
    renderPage(`/communities/${CID}/servers/${SID}#plugins`);
    await screen.findByText("survival");

    const panel = await screen.findByRole("tabpanel");
    expect(
      panel.querySelectorAll(
        "a[href], button, input, select, textarea, [tabindex]",
      ),
    ).toHaveLength(0);

    panel.focus();
    expect(panel).toHaveFocus();
  });
});

describe("ServerDetailPage lifecycle controls", () => {
  it("gates controls by state machine: running shows stop + restart, hides start", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByRole("button", { name: /Stop/ })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("serverDetail.restart") }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("serverDetail.start") }),
    ).not.toBeInTheDocument();
  });

  it("shows start (only) on a stopped server", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByRole("button", { name: t("serverDetail.start") }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Stop/ }),
    ).not.toBeInTheDocument();
  });

  // The API's start guard reads the intent and the assignment, never the
  // observed state: under a stopped intent with no Worker assigned it accepts a
  // start whatever the server reads.
  it.each(KNOWN)(
    "offers Start under a stopped intent with no Worker assigned at %s (#3860)",
    async (observed) => {
      mockApi.get.mockResolvedValue(
        server({
          observed_state: observed,
          desired_state: "stopped",
          assigned_worker_id: null,
        }),
      );
      renderPage();

      await screen.findByText("survival");
      expect(
        screen.getByRole("button", {
          name: t(
            observed === "crashed"
              ? "serverDetail.startCrashed"
              : "serverDetail.start",
          ),
        }),
      ).toBeEnabled();
      expect(
        screen.queryByText(t("serverDetail.startAwaitsRelease")),
      ).not.toBeInTheDocument();
    },
  );

  // The previous stop still holds its Worker for the final snapshot, and the
  // API refuses a start until the release (409 transition_conflict), whatever
  // the server reads: Start is shown disabled, with the reason.
  it.each(KNOWN)(
    "holds Start with the reason while the stop still holds the Worker at %s (#3818)",
    async (observed) => {
      mockApi.get.mockResolvedValue(
        server({
          observed_state: observed,
          desired_state: "stopped",
          assigned_worker_id: "worker-a",
        }),
      );
      renderPage();

      await screen.findByText("survival");
      const start = screen.getByRole("button", {
        name: t(
          observed === "crashed"
            ? "serverDetail.startCrashed"
            : "serverDetail.start",
        ),
      });
      expect(start).toBeDisabled();
      expect(start).toHaveAccessibleDescription(
        t("serverDetail.startAwaitsRelease"),
      );
      expect(
        screen.getByText(t("serverDetail.startAwaitsRelease")),
      ).toBeInTheDocument();
    },
  );

  it("shows no held-Start reason to a caller who may not start the server", async () => {
    mockCan = (code) => code !== "server:start";
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
      }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByText(t("serverDetail.startAwaitsRelease")),
    ).not.toBeInTheDocument();
  });

  describe("the release frame (#3818)", () => {
    let restoreWs: () => void;
    beforeEach(() => {
      restoreWs = installMockWebSocket();
    });
    afterEach(() => restoreWs());

    it("offers Start, drops Stop, the Worker badge and the hint once the Worker is released", async () => {
      mockApi.get.mockResolvedValue(
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: "worker-a",
        }),
      );
      renderPage();
      await screen.findByText("survival");
      expect(screen.getByRole("button", { name: /Stop/ })).toBeEnabled();

      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", { assigned_worker_id: null }),
        );
      });

      expect(
        screen.getByRole("button", { name: t("serverDetail.start") }),
      ).toBeEnabled();
      expect(
        screen.queryByText(t("serverDetail.startAwaitsRelease")),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: /Stop/ }),
      ).not.toBeInTheDocument();
      expect(screen.getByText(t("serverDetail.noWorker"))).toBeInTheDocument();
      expect(
        screen.queryByText(t("serverDetail.converging")),
      ).not.toBeInTheDocument();
    });
  });

  // A drained server keeps running under a stopped intent; the API's stop
  // converges it now while a Worker is still assigned.
  it("offers Stop for a server still running under a stopped intent", async () => {
    mockApi.get.mockResolvedValue(
      server({ observed_state: "running", desired_state: "stopped" }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByRole("button", { name: /Stop/ })).toBeEnabled();
  });

  // The API restarts only under a running intent and refuses a stopped one (409
  // invalid_transition) even while the process still runs.
  it("hides Restart for a server still running under a stopped intent", async () => {
    mockApi.get.mockResolvedValue(
      server({ observed_state: "running", desired_state: "stopped" }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByRole("button", { name: t("serverDetail.restart") }),
    ).not.toBeInTheDocument();
  });

  // The API also refuses a restart with no Worker assigned.
  it("hides Restart for a running intent once no worker is assigned", async () => {
    mockApi.get.mockResolvedValue(
      server({ observed_state: "running", assigned_worker_id: null }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByRole("button", { name: t("serverDetail.restart") }),
    ).not.toBeInTheDocument();
  });

  it("hides Stop under a stopped intent once no worker is assigned", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "running",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByRole("button", { name: /Stop/ }),
    ).not.toBeInTheDocument();
  });

  it("hides a control the caller may not perform", async () => {
    mockCan = (code) => code !== "server:restart";
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByRole("button", { name: t("serverDetail.restart") }),
    ).not.toBeInTheDocument();
  });

  it("force-stops via the dropdown with ?force=true after confirmation", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    mockApi.post.mockResolvedValue(server({ observed_state: "stopping" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
    );

    expect(
      screen.getByText(t("serverDetail.forceStop.dialogBody.lead")),
    ).toBeInTheDocument();
    expect(mockApi.post).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.forceStop.confirm"),
      }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/stop?force=true`,
      ),
    );
  });

  it("cancelling the force-stop confirmation does not send the request", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
    );

    expect(
      screen.getByText(t("serverDetail.forceStop.dialogBody.lead")),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

    expect(
      screen.queryByText(t("serverDetail.forceStop.dialogBody.lead")),
    ).not.toBeInTheDocument();
    // A send would have reached the API by now.
    await act(async () => {});
    expect(mockApi.post).not.toHaveBeenCalled();
  });

  it("graceful-stops via the dropdown without the force flag", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    mockApi.post.mockResolvedValue(server({ observed_state: "stopping" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("serverDetail.stopGraceful") }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/stop`,
      ),
    );
  });

  it("closes the stop menu on a click outside it", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    expect(
      screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
    ).toBeInTheDocument();

    fireEvent.click(document.body);
    expect(
      screen.queryByRole("menuitem", { name: t("serverDetail.stopForce") }),
    ).not.toBeInTheDocument();
  });

  it("closes the stop menu on Escape", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    expect(
      screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
    ).toBeInTheDocument();

    fireEvent.keyDown(document, { key: "Escape" });
    expect(
      screen.queryByRole("menuitem", { name: t("serverDetail.stopForce") }),
    ).not.toBeInTheDocument();
  });

  // Escape under an open dialog closes the dialog, not the menu. No tab opens a
  // dialog over the menu without the click that closes it, so one is mounted
  // beside the page.
  it("leaves an Escape to a dialog opened over the stop menu", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    const onClose = vi.fn();
    render(
      <Modal open title="over the menu" onClose={onClose}>
        body
      </Modal>,
    );
    const dialog = screen.getByRole("dialog");
    await waitFor(() => expect(dialog).toHaveFocus());

    fireEvent.keyDown(dialog, { key: "Escape" });

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(
      screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
    ).toBeInTheDocument();
  });

  // An Escape that cancels an IME conversion is the IME's.
  it.each([{ isComposing: true }, { keyCode: 229 }])(
    "keeps the stop menu open on an Escape the IME is composing with (%o)",
    async (composing) => {
      mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
      renderPage();

      await screen.findByText("survival");
      fireEvent.click(screen.getByRole("button", { name: /Stop/ }));

      const notPrevented = fireEvent.keyDown(document, {
        key: "Escape",
        ...composing,
      });

      expect(
        screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
      ).toBeInTheDocument();
      expect(notPrevented).toBe(true);
    },
  );

  describe("stop menu WAI-ARIA keyboard pattern (#496)", () => {
    function items() {
      return screen.getAllByRole("menuitem");
    }
    async function openWith(key: string) {
      mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
      mockApi.post.mockResolvedValue(server({ observed_state: "stopping" }));
      renderPage();
      await screen.findByText("survival");
      const trigger = screen.getByRole("button", { name: /Stop/ });
      trigger.focus();
      fireEvent.keyDown(trigger, { key });
      return trigger;
    }

    it("opening with Enter focuses the first item with roving tabindex", async () => {
      await openWith("Enter");
      const [graceful, force] = items();
      expect(graceful).toHaveFocus();
      expect(graceful).toHaveAttribute("tabindex", "0");
      expect(force).toHaveAttribute("tabindex", "-1");
    });

    it("opening with ArrowDown focuses the first item", async () => {
      await openWith("ArrowDown");
      expect(items()[0]).toHaveFocus();
    });

    it("opening with ArrowUp focuses the last item", async () => {
      await openWith("ArrowUp");
      const list = items();
      expect(list[list.length - 1]).toHaveFocus();
    });

    it("ArrowDown / ArrowUp move focus and wrap with roving tabindex", async () => {
      await openWith("Enter");
      const [graceful, force] = items();

      fireEvent.keyDown(graceful, { key: "ArrowDown" });
      expect(force).toHaveFocus();
      expect(force).toHaveAttribute("tabindex", "0");
      expect(graceful).toHaveAttribute("tabindex", "-1");

      fireEvent.keyDown(force, { key: "ArrowDown" });
      expect(graceful).toHaveFocus();

      fireEvent.keyDown(graceful, { key: "ArrowUp" });
      expect(force).toHaveFocus();
    });

    it("Home / End jump to the first / last item", async () => {
      await openWith("Enter");
      const [graceful, force] = items();

      fireEvent.keyDown(graceful, { key: "End" });
      expect(force).toHaveFocus();

      fireEvent.keyDown(force, { key: "Home" });
      expect(graceful).toHaveFocus();
    });

    it("type-ahead moves focus to the next item starting with the typed key", async () => {
      await openWith("Enter");
      const [graceful, force] = items();

      // "Force stop" starts with F.
      fireEvent.keyDown(graceful, { key: "f" });
      expect(force).toHaveFocus();

      // "Stop (graceful)" starts with S.
      fireEvent.keyDown(force, { key: "s" });
      expect(graceful).toHaveFocus();
    });

    // Shift is not a shortcut modifier: Shift+F is a capital F.
    it("type-ahead takes a letter typed with Shift", async () => {
      await openWith("Enter");
      const [graceful, force] = items();

      fireEvent.keyDown(graceful, { key: "F", shiftKey: true });

      expect(force).toHaveFocus();
    });

    // The browser's own shortcut, as Ctrl+F's find, still works.
    it.each([
      ["Ctrl+F", { key: "f", ctrlKey: true }, "Enter"],
      ["Ctrl+S", { key: "s", ctrlKey: true }, "ArrowUp"],
      ["Meta+F", { key: "f", metaKey: true }, "Enter"],
      ["Alt+F", { key: "f", altKey: true }, "Enter"],
    ])(
      "leaves %s to the browser, not to type-ahead",
      async (_shortcut, init, openKey) => {
        await openWith(openKey);
        const focused = document.activeElement as HTMLElement;
        expect(items()).toContain(focused);

        const notPrevented = fireEvent.keyDown(focused, init);

        expect(focused).toHaveFocus();
        expect(notPrevented).toBe(true);
      },
    );

    // A key the IME is composing with is the IME's.
    it.each([{ isComposing: true }, { keyCode: 229 }])(
      "leaves a letter the IME is composing with to it, not to type-ahead (%o)",
      async (composing) => {
        await openWith("Enter");
        const [graceful] = items();

        const notPrevented = fireEvent.keyDown(graceful, {
          key: "f",
          ...composing,
        });

        expect(graceful).toHaveFocus();
        expect(notPrevented).toBe(true);
      },
    );

    it.each([{ isComposing: true }, { keyCode: 229 }])(
      "keeps the menu open on an Escape the IME is composing with (%o)",
      async (composing) => {
        await openWith("Enter");
        const [graceful] = items();

        const notPrevented = fireEvent.keyDown(graceful, {
          key: "Escape",
          ...composing,
        });

        expect(graceful).toHaveFocus();
        expect(
          screen.getByRole("menuitem", { name: t("serverDetail.stopForce") }),
        ).toBeInTheDocument();
        expect(notPrevented).toBe(true);
      },
    );

    it("Enter activates the focused item (force requires confirmation)", async () => {
      await openWith("ArrowUp"); // focuses Force stop
      fireEvent.keyDown(items()[1], { key: "Enter" });
      expect(
        screen.getByText(t("serverDetail.forceStop.dialogBody.lead")),
      ).toBeInTheDocument();
      fireEvent.click(
        screen.getByRole("button", {
          name: t("serverDetail.forceStop.confirm"),
        }),
      );
      await waitFor(() =>
        expect(mockApi.post).toHaveBeenCalledWith(
          `/api/communities/${CID}/servers/${SID}/stop?force=true`,
        ),
      );
    });

    it("Space activates the focused item", async () => {
      await openWith("Enter"); // focuses Stop (graceful)
      fireEvent.keyDown(items()[0], { key: " " });
      await waitFor(() =>
        expect(mockApi.post).toHaveBeenCalledWith(
          `/api/communities/${CID}/servers/${SID}/stop`,
        ),
      );
    });

    it("Escape closes the menu and returns focus to the trigger", async () => {
      const trigger = await openWith("Enter");
      expect(items()[0]).toHaveFocus();

      fireEvent.keyDown(items()[0], { key: "Escape" });
      expect(
        screen.queryByRole("menuitem", { name: t("serverDetail.stopForce") }),
      ).not.toBeInTheDocument();
      expect(trigger).toHaveFocus();
    });

    it("returns focus to the trigger after keyboard activation of graceful (APG)", async () => {
      const trigger = await openWith("Enter");
      fireEvent.keyDown(items()[0], { key: "Enter" });
      expect(
        screen.queryByRole("menuitem", { name: t("serverDetail.stopForce") }),
      ).not.toBeInTheDocument();
      expect(trigger).toHaveFocus();
    });

    it("returns focus to the trigger after click activation of force via confirm (APG)", async () => {
      const trigger = await openWith("Enter");
      fireEvent.click(items()[1]);
      expect(
        screen.queryByRole("menuitem", { name: t("serverDetail.stopForce") }),
      ).not.toBeInTheDocument();
      fireEvent.click(
        screen.getByRole("button", {
          name: t("serverDetail.forceStop.confirm"),
        }),
      );
      expect(trigger).toHaveFocus();
    });
  });

  it("stops a server that is still starting (#5767)", async () => {
    mockApi.get.mockResolvedValue(
      server({ desired_state: "running", observed_state: "starting" }),
    );
    let rejectPost!: (err: unknown) => void;
    mockApi.post.mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectPost = reject;
      }),
    );
    renderPage();
    const statePill = () =>
      document.querySelector(".detail-title .pill")?.textContent;

    fireEvent.click(await screen.findByRole("button", { name: /Stop/ }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("serverDetail.stopGraceful") }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/stop`,
      ),
    );
    // Held, and shown stopping, until the stop answers.
    expect(statePill()).toBe(t("dashboard.state.stopping"));
    // The closed menu gave it the focus, which it keeps.
    expect(screen.getByRole("button", { name: /Stop/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );

    act(() => rejectPost(new ApiError(409, { reason: "worker_busy" })));

    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.lifecycle.stopPending")),
      ),
    ).toBeInTheDocument();
    expect(statePill()).toBe(t("dashboard.state.starting"));
    expect(screen.getByRole("button", { name: /Stop/ })).toBeEnabled();
  });

  it("routes a lifecycle 403 through the permission glue", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "server:restart" }),
    );
    renderPage();

    await screen.findByText("survival");
    // restart is permitted by the resolver but the server denies at run-time.
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.restart") }),
    );

    expect(
      await screen.findByText(
        aboutServer(
          "survival",
          t("permissions.deniedNamed", { permission: "server:restart" }),
        ),
      ),
    ).toBeInTheDocument();
  });

  describe("optimistic state transition (#1071)", () => {
    let restoreWs: () => void;
    beforeEach(() => {
      restoreWs = installMockWebSocket();
    });
    afterEach(() => restoreWs());

    it("wires the header controls to the optimistic lifecycle", async () => {
      // The transition state machine itself is covered in
      // useLifecycleMutation.test.tsx; this pins the detail page's wiring: the
      // header pill's detail cache, the live status frame landing in that same
      // cache, the controls held while in flight, the dashboard list refreshed
      // on settle, and the toast receiving the verb (command_failed reads
      // differently for restart).
      mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
      let rejectPost!: (err: unknown) => void;
      mockApi.post.mockReturnValue(
        new Promise((_resolve, reject) => {
          rejectPost = reject;
        }),
      );
      const { queryClient } = renderPage();
      queryClient.setQueryData(serversKey(CID), [server()]);
      const statePill = () =>
        document.querySelector(".detail-title .pill")?.textContent;

      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.restart") }),
      );

      await waitFor(() =>
        expect(statePill()).toBe(t("dashboard.state.restarting")),
      );
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/restart`,
      );
      expect(
        screen.queryByRole("button", { name: t("serverDetail.restart") }),
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: t("serverDetail.export") }),
      ).toBeDisabled();

      // The server crashes mid-flight: stop applies again, but the open
      // request still holds it.
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          JSON.stringify({
            stream: "status",
            ts: "t",
            payload: { state: "crashed", detail: "" },
          }),
        );
      });
      expect(screen.getByRole("button", { name: /Stop/ })).toBeDisabled();

      // Hang the settle refetch so the pill below is the cache, not a reload.
      mockApi.get.mockReturnValue(new Promise(() => {}));
      act(() => rejectPost(new ApiError(409, { reason: "command_failed" })));

      expect(
        await screen.findByText(
          aboutServer("survival", t("dashboard.lifecycle.restartPending")),
        ),
      ).toBeInTheDocument();
      // The failed restart does not roll the newer crash back to "running".
      expect(statePill()).toBe(t("dashboard.state.crashed"));
      expect(screen.getByRole("button", { name: /Stop/ })).toBeEnabled();
      expect(queryClient.getQueryState(serversKey(CID))?.isInvalidated).toBe(
        true,
      );
    });

    it("wires the Start button to POST start and the starting pill", async () => {
      // The test above drives Restart; this pins that Start on a stopped server
      // sends its own verb and writes its own transitional state.
      mockApi.get.mockResolvedValue(
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: null,
        }),
      );
      mockApi.post.mockReturnValue(new Promise(() => {}));
      const { queryClient } = renderPage();
      const statePill = () =>
        document.querySelector(".detail-title .pill")?.textContent;

      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.start") }),
      );

      await waitFor(() =>
        expect(statePill()).toBe(t("dashboard.state.starting")),
      );
      expect(mockApi.post).toHaveBeenCalledTimes(1);
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/start`,
      );
      expect(
        queryClient.getQueryData<{ observed_state: string }>(
          serverKey(CID, SID),
        )?.observed_state,
      ).toBe("starting");
    });

    it("offers no Start again after a start succeeds, until the refetch answers (#3860)", async () => {
      // Start does not read the observed state, so the optimistic `starting`
      // does not hide it. With no status frame, the cache still holds the
      // stopped intent until the settle refetch answers.
      const serverPath = `/api/communities/${CID}/servers/${SID}`;
      mockApi.get.mockResolvedValue(
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: null,
        }),
      );
      mockApi.post.mockResolvedValue(
        server({
          observed_state: "stopped",
          desired_state: "running",
          assigned_worker_id: "worker-a",
        }),
      );
      renderPage();
      const enabledStarts = () =>
        screen
          .queryAllByRole("button", { name: t("serverDetail.start") })
          .filter((button) => !(button as HTMLButtonElement).disabled);

      await screen.findByText("survival");
      let answerRefetch!: (value: unknown) => void;
      mockApi.get.mockReturnValue(
        new Promise((resolve) => {
          answerRefetch = resolve;
        }),
      );
      const reads = mockApi.get.mock.calls.length;
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.start") }),
      );

      await waitFor(() =>
        expect(
          mockApi.get.mock.calls.slice(reads).map(([path]) => path),
        ).toContain(serverPath),
      );
      expect(enabledStarts()).toEqual([]);

      act(() =>
        answerRefetch(
          server({
            observed_state: "starting",
            desired_state: "running",
            assigned_worker_id: "worker-a",
          }),
        ),
      );
      expect(
        await screen.findByText(`${t("serverDetail.worker")}: worker`),
      ).toBeInTheDocument();
      expect(enabledStarts()).toEqual([]);
    });
  });
});

// The last stop was released without its final snapshot: the header says why,
// and that the Worker still holds the working set, until the API clears it.
describe("ServerDetailPage a server whose final snapshot failed (#3977)", () => {
  function failed(reason: string | null) {
    return server({
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
      final_snapshot_failure: reason,
      final_snapshot_failed_worker_id:
        reason === null ? null : "9d4adc8c-99f8-43bf-8ebf-dd1104d6fd10",
    });
  }

  const notice = () =>
    screen.queryByText(t("serverDetail.snapshotFailed.title"));

  // Both the words of a known reason and the status of one this client does not
  // word name the reason the API sent. A start on that same Worker loses the
  // working set too while a player-group change is owed, unless that Worker
  // finds the files damaged and keeps them. A delete loses it as well.
  it.each([
    [
      "en",
      "transfer_failed",
      /transfer_failed.*Host 9d4adc8c still holds.*starts on another host.*If it starts on the same host.*player-group change.*Deleting the server also loses the changes since the last snapshot\..*If that host finds the files damaged, it keeps them.*platform administrator has recovered the world/,
    ],
    [
      "en",
      "invalid_state",
      /invalid_state.*Host 9d4adc8c still holds.*starts on another host.*If it starts on the same host.*player-group change.*Deleting the server also loses the changes since the last snapshot\..*If that host finds the files damaged, it keeps them.*platform administrator has recovered the world/,
    ],
    [
      "ja",
      "transfer_failed",
      /transfer_failed.*ホスト 9d4adc8c に残っています.*別のホストで起動すると.*元のホストで起動しても.*プレイヤーグループ.*サーバーを削除した場合も、前回のスナップショット以降の変更は失われます。.*元のホストがファイルの破損を検出した場合は、ファイルを保持し.*プラットフォーム管理者がワールドを復旧するまで/,
    ],
    [
      "ja",
      "invalid_state",
      /invalid_state.*ホスト 9d4adc8c に残っています.*別のホストで起動すると.*元のホストで起動しても.*プレイヤーグループ.*サーバーを削除した場合も、前回のスナップショット以降の変更は失われます。.*元のホストがファイルの破損を検出した場合は、ファイルを保持し.*プラットフォーム管理者がワールドを復旧するまで/,
    ],
  ] as const)(
    "names the reason, the Worker that holds the working set, and a start there or a delete that loses it (%s, %s)",
    async (language, reason, body) => {
      mockApi.get.mockResolvedValue(failed(reason));
      setLanguage(language);
      try {
        renderPage();
        await screen.findByText("survival");
        expect(notice()).toBeInTheDocument();
        expect(notice()?.closest(".snapshot-failed-notice")).toHaveTextContent(
          body,
        );
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  // A failed answer does not prove the save failed: the data plane may still
  // have published the upload. The title and the reason say only that the save
  // could not be confirmed.
  it.each([
    [
      "en",
      "The final save could not be confirmed",
      /Reason: the host could not confirm that the save reached storage \(transfer_failed\)\./,
    ],
    [
      "ja",
      "最終スナップショットの保存を確認できませんでした",
      /理由: ホストは、スナップショットがストレージに届いたことを確認できませんでした \(transfer_failed\)。/,
    ],
  ] as const)(
    "says a transfer_failed save could not be confirmed, not that it failed (%s)",
    async (language, title, reason) => {
      mockApi.get.mockResolvedValue(failed("transfer_failed"));
      setLanguage(language);
      try {
        renderPage();
        await screen.findByText("survival");
        expect(screen.getByText(title)).toBeInTheDocument();
        expect(screen.getByText(reason)).toBeInTheDocument();
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  // A stop still held whose final snapshot keeps meeting a session end has its
  // own notice, which names the host to check. Any other reason keeps the
  // notice above.
  it.each([
    [
      "en",
      "session_ended",
      "serverDetail.snapshotFailed.sessionEnded.title",
      /Host 9d4adc8c keeps losing its connection.*Check host 9d4adc8c/,
    ],
    [
      "ja",
      "session_ended",
      "serverDetail.snapshotFailed.sessionEnded.title",
      /ホスト 9d4adc8c は.*ホスト 9d4adc8c を確認してください/,
    ],
    [
      "en",
      "transfer_failed",
      "serverDetail.snapshotFailed.title",
      /transfer_failed.*Host 9d4adc8c still holds/,
    ],
  ] as const)(
    "shows the notice of a held server's reason (%s, %s)",
    async (language, reason, title, body) => {
      mockApi.get.mockResolvedValue(
        server({
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: "9d4adc8c-99f8-43bf-8ebf-dd1104d6fd10",
          final_snapshot_failure: reason,
          final_snapshot_failed_worker_id:
            "9d4adc8c-99f8-43bf-8ebf-dd1104d6fd10",
        }),
      );
      setLanguage(language);
      try {
        renderPage();
        await screen.findByText("survival");
        const shown = screen
          .getByText(t(title))
          .closest(".snapshot-failed-notice");
        expect(shown).toHaveTextContent(body);
        // What happened and what to do stay in view; the rest waits behind a
        // disclosure that is closed at first.
        const details = shown?.querySelector("details");
        expect(details).not.toHaveAttribute("open");
        expect(details).not.toHaveTextContent(body);
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  // Stop stays offered while the host is away, and there it releases the
  // server without the save instead of retrying it, so the notice keeps that
  // in view beside the line that offers the stop.
  it("keeps in view what another stop does while the host is offline", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: "9d4adc8c-99f8-43bf-8ebf-dd1104d6fd10",
        final_snapshot_failure: "session_ended",
        final_snapshot_failed_worker_id: "9d4adc8c-99f8-43bf-8ebf-dd1104d6fd10",
      }),
    );
    renderPage();
    await screen.findByText("survival");

    const offlineStop = screen.getByText(
      t("serverDetail.snapshotFailed.sessionEnded.body.offlineStop"),
    );
    expect(offlineStop.closest(".snapshot-failed-notice")).not.toBeNull();
    expect(offlineStop.closest("details")).toBeNull();
  });

  it("shows no notice for a server with no failure recorded", async () => {
    mockApi.get.mockResolvedValue(failed(null));
    renderPage();
    await screen.findByText("survival");
    expect(notice()).not.toBeInTheDocument();
  });

  it("follows the frames that record and clear the failure", async () => {
    const restoreWs = installMockWebSocket();
    try {
      // Every REST read answers none, so the frames alone show and clear it.
      mockApi.get.mockResolvedValue(failed(null));
      renderPage();
      await screen.findByText("survival");
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", {
            final_snapshot_failure: "transfer_failed",
            final_snapshot_failed_worker_id: "worker-a",
          }),
        );
      });
      expect(notice()).toBeInTheDocument();

      act(() => {
        MockWebSocket.last().message(
          serverFrame("status", {
            state: "running",
            final_snapshot_failure: null,
            final_snapshot_failed_worker_id: null,
          }),
        );
      });
      expect(notice()).not.toBeInTheDocument();
    } finally {
      restoreWs();
    }
  });
});

// A stop's Worker refused the final snapshot BUSY or UNAVAILABLE and holds the
// server, with no bound, until a retry succeeds. The header says so, and a
// holder of server:stop may release it without the snapshot.
describe("ServerDetailPage a server held by a refused final snapshot (#4057)", () => {
  function held(refusal: string | null) {
    return server({
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "worker-a",
      final_snapshot_refusal: refusal,
    });
  }

  // Held by final snapshots that kept meeting the end of the host's session,
  // with ``refusal`` recorded too, or none.
  function sessionEndedHold(refusal: string | null) {
    return server({
      ...held(refusal),
      final_snapshot_failure: "session_ended",
      final_snapshot_failed_worker_id: "worker-a",
    });
  }

  function releaseButton() {
    return screen.queryByRole("button", {
      name: t("serverDetail.release.button"),
    });
  }

  async function openRelease() {
    await screen.findByText("survival");
    const release = releaseButton();
    expect(release).not.toBeNull();
    fireEvent.click(release as HTMLElement);
    return screen.getByRole("dialog", {
      name: t("serverDetail.release.dialogTitle"),
    });
  }

  it.each(["busy", "unavailable"] as const)(
    "shows the held notice for a %s refusal read with the server, as Start's reason",
    async (refusal) => {
      mockApi.get.mockResolvedValue(held(refusal));
      renderPage();

      await screen.findByText("survival");
      const notice = t(`serverDetail.held.${refusal}`);
      expect(screen.getByText(notice)).toBeInTheDocument();
      const start = screen.getByRole("button", {
        name: t("serverDetail.start"),
      });
      expect(start).toBeDisabled();
      expect(start).toHaveAccessibleDescription(notice);
      expect(
        screen.queryByText(t("serverDetail.startAwaitsRelease")),
      ).not.toBeInTheDocument();
    },
  );

  // The notice is about the server, not about the Start button.
  it("shows the held notice to a caller who may not start the server", async () => {
    mockCan = (code) => code !== "server:start";
    mockApi.get.mockResolvedValue(held("busy"));
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByText(t("serverDetail.held.busy"))).toBeInTheDocument();
  });

  // A stop whose final snapshot has yet to settle is held too, but may still
  // get its snapshot, so the API refuses to release it.
  it("offers the release only while a refusal holds the server", async () => {
    mockApi.get.mockResolvedValue(held(null));
    const { unmount } = renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByText(t("serverDetail.startAwaitsRelease")),
    ).toBeInTheDocument();
    expect(releaseButton()).not.toBeInTheDocument();
    unmount();

    mockApi.get.mockResolvedValue(held("busy"));
    renderPage();
    await screen.findByText("survival");
    expect(releaseButton()).toBeEnabled();
  });

  it("offers the release only with server:stop", async () => {
    mockCan = (code) => code !== "server:stop";
    mockApi.get.mockResolvedValue(held("busy"));
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByText(t("serverDetail.held.busy"))).toBeInTheDocument();
    expect(releaseButton()).not.toBeInTheDocument();
  });

  // Force only picks how the server is stopped: the release is its own control,
  // beside the Stop menu and never in it.
  it("never offers the release inside the Stop menu", async () => {
    mockApi.get.mockResolvedValue(held("busy"));
    renderPage();

    await screen.findByText("survival");
    expect(releaseButton()?.closest(".stop-control")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    expect(
      within(screen.getByRole("menu"))
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual([t("serverDetail.stopGraceful"), t("serverDetail.stopForce")]);
  });

  // A hold whose final snapshot keeps meeting the end of the host's session has
  // no bound either, so it is released the same way.
  it("offers the release of a server held by session ends, through the same dialog", async () => {
    mockApi.get.mockResolvedValue(sessionEndedHold(null));
    mockApi.post.mockResolvedValue(
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByText(t("serverDetail.snapshotFailed.sessionEnded.title")),
    ).toBeInTheDocument();
    const dialog = await openRelease();
    expect(
      within(dialog).getByText(t("serverDetail.release.dialogBody.lead")),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: t("common.cancel") }),
    ).toHaveFocus();
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("serverDetail.release.confirm"),
      }),
    );
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/release-without-snapshot`,
      ),
    );
  });

  // A refusal recorded beside the session ends, before or after them, holds the
  // server while its host is away, so another stop does not release it as the
  // session-end notice says. The refusal's notice and its release stand alone.
  it("shows the refusal's notice, not the session-end one, when both hold the server", async () => {
    mockApi.get.mockResolvedValue(sessionEndedHold("busy"));
    renderPage();

    await screen.findByText("survival");
    expect(screen.getByText(t("serverDetail.held.busy"))).toBeInTheDocument();
    expect(releaseButton()).toBeEnabled();
    expect(
      screen.queryByText(t("serverDetail.snapshotFailed.sessionEnded.title")),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.snapshotFailed.title")),
    ).not.toBeInTheDocument();
  });

  it("releases through its own dialog to the release endpoint", async () => {
    mockApi.get.mockResolvedValue(held("unavailable"));
    mockApi.post.mockResolvedValue(
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    );
    renderPage();

    const dialog = await openRelease();
    expect(
      within(dialog).getByText(t("serverDetail.release.dialogBody.lead")),
    ).toBeInTheDocument();
    // A start on another Worker loses the progression, and so does a start on
    // that same Worker while a player-group change is owed, unless that Worker
    // finds the files damaged and keeps them.
    for (const key of [
      "serverDetail.release.dialogBody.otherHost",
      "serverDetail.unsavedChanges.sameHost",
      "serverDetail.unsavedChanges.damagedFiles",
    ] as const) {
      expect(within(dialog).getByText(t(key))).toBeInTheDocument();
    }
    // Cancel takes the default focus: the confirm gives up the progression
    // since the last snapshot, and cannot be undone.
    expect(
      within(dialog).getByRole("button", { name: t("common.cancel") }),
    ).toHaveFocus();
    expect(mockApi.post).not.toHaveBeenCalled();

    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("serverDetail.release.confirm"),
      }),
    );
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/release-without-snapshot`,
      ),
    );
    expect(mockApi.post).toHaveBeenCalledTimes(1);
  });

  // The force-stop dialog is about how a live process is stopped; this one
  // about what the release gives up (WEBUI_SPEC.md 2.3).
  it("words its dialog apart from the force-stop dialog", async () => {
    mockApi.get.mockResolvedValue(held("busy"));
    renderPage();

    const dialog = await openRelease();
    expect(
      within(dialog).queryByText(t("serverDetail.forceStop.dialogBody.lead")),
    ).not.toBeInTheDocument();
    expect(
      within(dialog).queryByRole("button", {
        name: t("serverDetail.forceStop.confirm"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", {
        name: t("serverDetail.forceStop.dialogTitle"),
      }),
    ).not.toBeInTheDocument();
  });

  it("sends nothing when the release is cancelled", async () => {
    mockApi.get.mockResolvedValue(held("busy"));
    renderPage();

    const dialog = await openRelease();
    fireEvent.click(
      within(dialog).getByRole("button", { name: t("common.cancel") }),
    );
    expect(
      screen.queryByText(t("serverDetail.release.dialogBody.lead")),
    ).not.toBeInTheDocument();
    // A send would have reached the API by now.
    await act(async () => {});
    expect(mockApi.post).not.toHaveBeenCalled();
  });

  it.each([
    ["invalid_transition", "serverDetail.release.error.notHeld"],
    ["transition_conflict", "serverDetail.release.error.inFlight"],
  ] as const)(
    "toasts a release refused 409 %s by its reason",
    async (reason, key) => {
      mockApi.get.mockResolvedValue(held("busy"));
      mockApi.post.mockRejectedValue(new ApiError(409, { reason }));
      renderPage();

      const dialog = await openRelease();
      fireEvent.click(
        within(dialog).getByRole("button", {
          name: t("serverDetail.release.confirm"),
        }),
      );
      expect(
        await screen.findByText(aboutServer("survival", t(key))),
      ).toBeInTheDocument();
    },
  );

  // A held server's stop whose Worker is gone releases nothing, so it is not
  // told to stop again to release it now.
  it("words a held server's offline stop apart from an undelivered one", async () => {
    mockApi.get.mockResolvedValue(held("busy"));
    mockApi.post.mockRejectedValue(
      new ApiError(503, {
        reason: "worker_unavailable",
        worker_state: "not_connected",
      }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: t("serverDetail.stopGraceful") }),
    );
    expect(
      await screen.findByText(
        aboutServer("survival", t("dashboard.lifecycle.stopHeldWorkerOffline")),
      ),
    ).toBeInTheDocument();
  });

  describe("live", () => {
    let restoreWs: () => void;
    beforeEach(() => {
      restoreWs = installMockWebSocket();
    });
    afterEach(() => restoreWs());

    it("shows the held notice and the release from a refusal frame", async () => {
      // Every REST read answers no refusal, so the frame alone shows it.
      mockApi.get.mockResolvedValue(held(null));
      renderPage();
      await screen.findByText("survival");
      expect(
        screen.queryByText(t("serverDetail.held.busy")),
      ).not.toBeInTheDocument();

      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", { final_snapshot_refusal: "busy" }),
        );
      });

      expect(screen.getByText(t("serverDetail.held.busy"))).toBeInTheDocument();
      expect(releaseButton()).toBeEnabled();
    });

    it("clears the held notice and the release on the release frame", async () => {
      // Every REST read still answers held, so the frame alone clears it.
      mockApi.get.mockResolvedValue(held("unavailable"));
      renderPage();
      await screen.findByText("survival");
      expect(
        screen.getByText(t("serverDetail.held.unavailable")),
      ).toBeInTheDocument();

      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", {
            assigned_worker_id: null,
            final_snapshot_refusal: null,
          }),
        );
      });

      expect(
        screen.queryByText(t("serverDetail.held.unavailable")),
      ).not.toBeInTheDocument();
      expect(releaseButton()).not.toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: t("serverDetail.start") }),
      ).toBeEnabled();
    });
  });

  // Settled either way, the release refetches the server and the list. A
  // success holds the controls until that refetch answers, as a lifecycle
  // success does: until then the cache still shows the server held. The socket
  // is installed but never opens, so no drop refetch stands in for the settle
  // refetch.
  describe("the release's settle refetch", () => {
    const serverPath = `/api/communities/${CID}/servers/${SID}`;
    const stopButton = () => screen.getByRole("button", { name: /Stop/ });
    let restoreWs: () => void;
    beforeEach(() => {
      restoreWs = installMockWebSocket();
    });
    afterEach(() => restoreWs());

    it("holds the controls through a release that succeeds until the refetch answers", async () => {
      const released = server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      });
      mockApi.get.mockResolvedValue(held("busy"));
      let answerPost!: (value: unknown) => void;
      mockApi.post.mockReturnValue(
        new Promise((resolve) => {
          answerPost = resolve;
        }),
      );
      const { queryClient } = renderPage();
      queryClient.setQueryData(serversKey(CID), [held("busy")]);

      const dialog = await openRelease();
      fireEvent.click(
        within(dialog).getByRole("button", {
          name: t("serverDetail.release.confirm"),
        }),
      );
      await waitFor(() => expect(stopButton()).toBeDisabled());

      let answerRefetch!: (value: unknown) => void;
      mockApi.get.mockReturnValue(
        new Promise((resolve) => {
          answerRefetch = resolve;
        }),
      );
      const reads = mockApi.get.mock.calls.length;
      await act(async () => answerPost(released));

      await waitFor(() =>
        expect(
          mockApi.get.mock.calls.slice(reads).map(([path]) => path),
        ).toContain(serverPath),
      );
      expect(queryClient.getQueryState(serversKey(CID))?.isInvalidated).toBe(
        true,
      );
      // A settled mutation renders a task later; flush it, so a success that
      // did not wait for the refetch would show here.
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(stopButton()).toBeDisabled();

      act(() => answerRefetch(released));
      await waitFor(() => expect(releaseButton()).not.toBeInTheDocument());
      expect(
        screen.getByRole("button", { name: t("serverDetail.start") }),
      ).toBeEnabled();
    });

    it("refetches after a release that fails and frees the controls at once", async () => {
      mockApi.get.mockResolvedValue(held("busy"));
      mockApi.post.mockRejectedValue(
        new ApiError(409, { reason: "invalid_transition" }),
      );
      const { queryClient } = renderPage();
      queryClient.setQueryData(serversKey(CID), [held("busy")]);

      const dialog = await openRelease();
      // The refetch never answers: a failure does not wait for it.
      mockApi.get.mockReturnValue(new Promise(() => {}));
      const reads = mockApi.get.mock.calls.length;
      fireEvent.click(
        within(dialog).getByRole("button", {
          name: t("serverDetail.release.confirm"),
        }),
      );

      expect(
        await screen.findByText(
          aboutServer("survival", t("serverDetail.release.error.notHeld")),
        ),
      ).toBeInTheDocument();
      await waitFor(() =>
        expect(
          mockApi.get.mock.calls.slice(reads).map(([path]) => path),
        ).toContain(serverPath),
      );
      expect(queryClient.getQueryState(serversKey(CID))?.isInvalidated).toBe(
        true,
      );
      await waitFor(() => expect(stopButton()).toBeEnabled());
    });
  });
});

describe("ServerDetailPage a server whose snapshots are refused (#900)", () => {
  function refused(overrides: Record<string, unknown> = {}) {
    return server({
      working_set_condition: {
        reason: "working_set_incomplete",
        affected_count: 2,
        directories: [
          { directory: "world/region", missing: ["r.0.1.mca", "r.1.1.mca"] },
          { directory: "world/DIM-1/region", missing: ["r.0.0.mca"] },
        ],
        truncated: false,
        ...overrides,
      },
    });
  }

  // A corrupt set's refusal names no files. Once the server is stopped, its
  // host neither starts it nor replaces its world, so a platform administrator
  // recovers it: a backup restore and a start do not.
  const corrupt = server({
    working_set_condition: {
      reason: "working_set_corrupt",
      affected_count: null,
      directories: null,
      truncated: null,
    },
  });

  // Only the Worker reads the refusal, so the page says what it means and
  // how to recover (STORAGE.md Sections 4.5 and 8), to every reader.
  it.each([
    [
      "en",
      "incomplete",
      "Snapshots are refused: region files are missing",
      /stop the server\. Then restore a backup if the files were lost by accident, or delete the same files in the Files tab if you removed them on purpose\..*This notice clears once a snapshot succeeds\./,
    ],
    [
      "ja",
      "incomplete",
      "スナップショットが拒否されています: リージョンファイルが欠けています",
      /サーバーを停止してください。.*誤って失われた場合はバックアップを復元し、意図して削除した場合はファイルタブで同じファイルを削除してください。.*スナップショットが成功すると消えます。/,
    ],
    [
      "en",
      "corrupt",
      "The latest snapshot was refused: region files were damaged",
      /not saved, because a region check found damaged region files in its world\. Snapshots of a world with damaged region files are refused\..*If the world has not been recovered yet, stop the server: a platform administrator then recovers the world, after which the server can start again\..*This notice clears once a snapshot succeeds, so it can still show after the world is recovered\./,
    ],
    [
      "ja",
      "corrupt",
      "最新のスナップショットが拒否されました: リージョンファイルが破損していました",
      /保存されていません。リージョンチェックで、ワールドに破損したリージョンファイルが見つかったためです。破損したリージョンファイルがあるワールドのスナップショットは拒否されます。.*ワールドがまだ復旧されていない場合は、サーバーを停止してください。その後プラットフォーム管理者がワールドを復旧すると、サーバーを再び起動できます。.*この表示はスナップショットが成功すると消えるため、ワールドの復旧後も残っていることがあります。/,
    ],
  ] as const)(
    "shows the notice with its recovery (%s, %s)",
    async (language, reason, title, body) => {
      mockApi.get.mockResolvedValue(
        reason === "incomplete" ? refused() : corrupt,
      );
      setLanguage(language);
      try {
        renderPage();
        await screen.findByText("survival");
        expect(
          screen.getByText(title).closest(".working-set-notice"),
        ).toHaveTextContent(body);
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  // A server with no condition shows none, nor does a reason this client
  // does not word.
  it.each([
    [null],
    [
      {
        reason: "working_set_unworded",
        affected_count: null,
        directories: null,
        truncated: null,
      },
    ],
  ])("shows no notice for %j", async (condition) => {
    mockApi.get.mockResolvedValue(server({ working_set_condition: condition }));
    const { container } = renderPage();

    await screen.findByText("survival");
    expect(container.querySelector(".working-set-notice")).toBeNull();
  });

  // The recovery of a removal on purpose needs the names: the notice lists
  // those the refusal named, by folder, and says when the list was shortened.
  it.each([
    [false, false],
    [true, true],
  ])(
    "lists the missing files by folder (truncated: %s)",
    async (truncated, saysShortened) => {
      mockApi.get.mockResolvedValue(refused({ truncated }));
      renderPage();

      await screen.findByText("survival");
      expect(
        screen.getByText("world/region: r.0.1.mca, r.1.1.mca"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("world/DIM-1/region: r.0.0.mca"),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(
          t("serverDetail.workingSet.incomplete.truncated"),
        ) !== null,
      ).toBe(saysShortened);
    },
  );
});

describe("ServerDetailPage a server whose world a host holds damaged (#3204)", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  // No start is sent while a host holds the world damaged, until a platform
  // administrator has recovered it and cleared the hold. Its notice stands in
  // for the corrupt one, and follows the status frames of the hold.
  it("shows the hold's notice instead of the corrupt one while it is set", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
        working_set_condition: {
          reason: "working_set_corrupt",
          affected_count: null,
          directories: null,
          truncated: null,
        },
      }),
    );
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByText(t("serverDetail.workingSet.corrupt.title")),
    ).toBeInTheDocument();

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", { working_set_torn_worker_id: "worker-b" }),
      );
    });

    // The hold stands while the administrator recovers the world, after it has
    // left the host, so the notice does not say where the world is now or that
    // it is damaged now.
    expect(
      await screen.findByText("Cannot start: the world was found damaged"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        `A region check found damaged region files in this server's world on host ${shortId("worker-b")}. The server cannot be started on any host until a platform administrator has recovered the world.`,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "This notice clears once a platform administrator clears the hold.",
      ),
    ).toBeInTheDocument();
    try {
      act(() => {
        setLanguage("ja");
      });
      expect(
        screen.getByText("起動できません: ワールドの破損が見つかりました"),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          `リージョンチェックで、ホスト ${shortId("worker-b")} 上のこのサーバーのワールドに破損したリージョンファイルが見つかりました。プラットフォーム管理者がワールドを復旧するまで、このサーバーはどのホストでも起動できません。`,
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "この表示は、プラットフォーム管理者が保留を解除すると消えます。",
        ),
      ).toBeInTheDocument();
    } finally {
      act(() => {
        setLanguage("en");
      });
    }
    expect(
      screen.queryByText(t("serverDetail.workingSet.corrupt.title")),
    ).not.toBeInTheDocument();

    act(() => {
      MockWebSocket.last().message(
        serverFrame("status", { working_set_torn_worker_id: null }),
      );
    });

    await waitFor(() =>
      expect(
        screen.queryByText(t("serverDetail.workingSetTorn.title")),
      ).not.toBeInTheDocument(),
    );
    // The clear leaves the condition, so the corrupt notice is back until a
    // snapshot publishes. The world was recovered and the server can start, so
    // the notice claims no damage now, no untouched saved copy, and no block on
    // the start.
    const notice = screen.getByText(
      t("serverDetail.workingSet.corrupt.title"),
    ).parentElement;
    expect(notice?.textContent).not.toMatch(/are damaged|unchanged|cannot/);
    expect(notice?.textContent).toMatch(
      /can still show after the world is recovered\.$/,
    );
  });
});

describe("ServerDetailPage a server whose creation did not finish (#4068)", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  function unfinished() {
    return server({
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: null,
      creation_incomplete: true,
    });
  }

  // The banner covers a creation still running, so it says what a scheduled
  // start meets, and the frame that ends the creation takes it down.
  it("shows the banner until the creation's end frame", async () => {
    mockApi.get.mockResolvedValue(unfinished());
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByText(t("serverDetail.creationIncomplete.title")),
    ).toBeInTheDocument();
    const lead = t("serverDetail.creationIncomplete.body.lead");
    expect(screen.getByText(lead)).toBeInTheDocument();
    expect(lead).toMatch(/still running/);
    expect(t("serverDetail.creationIncomplete.body.files")).toMatch(
      /scheduled start of it is recorded as a failure/,
    );
    expect(t("serverDetail.creationIncomplete.title")).toBe(
      "Creation did not finish",
    );

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", { creation_incomplete: false }),
      );
    });

    await waitFor(() =>
      expect(
        screen.queryByText(t("serverDetail.creationIncomplete.title")),
      ).not.toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: t("serverDetail.start") }),
    ).toBeEnabled();
  });

  it("holds Start with the banner as its reason", async () => {
    mockApi.get.mockResolvedValue(unfinished());
    renderPage();

    await screen.findByText("survival");
    const start = screen.getByRole("button", { name: t("serverDetail.start") });
    expect(start).toBeDisabled();
    expect(start).toHaveAccessibleDescription(
      `${t("serverDetail.creationIncomplete.body.lead")} ${t("serverDetail.creationIncomplete.body.action")}`,
    );
  });

  // The API refuses the export as it does the start (409 creation_incomplete):
  // its archive would import as a whole server.
  it("holds both Exports with the banner as their reason", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
        creation_incomplete: true,
      },
    });
    renderPage();

    await screen.findByText("survival");
    const body = `${t("serverDetail.creationIncomplete.body.lead")} ${t("serverDetail.creationIncomplete.body.action")}`;
    expect(body).toMatch(/cannot be started or exported/);
    const header = screen.getByRole("button", {
      name: t("serverDetail.export"),
    });
    expect(header).toBeDisabled();
    expect(header).toHaveAccessibleDescription(body);
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
    const danger = screen.getByRole("button", {
      name: t("serverDetail.danger.exportButton"),
    });
    expect(danger).toBeDisabled();
    expect(danger).toHaveAccessibleDescription(body);
  });
});

describe("ServerDetailPage export (minted grant, #2353)", () => {
  const GRANT_PATH = `/api/communities/${CID}/servers/${SID}/export/download-grant`;
  const GRANT_URL = `/api/communities/${CID}/servers/${SID}/export?grant=jwt-1`;
  // A stopped server its stop has released: the API mints the export grant.
  const released = {
    observed_state: "stopped",
    desired_state: "stopped",
    assigned_worker_id: null,
  };
  const clicks: HTMLAnchorElement[] = [];
  let fetchSpy: MockInstance<typeof fetch>;

  /** URLs the page requested itself, rather than handing to the browser. */
  const fetchedUrls = () => fetchSpy.mock.calls.map(([input]) => String(input));

  beforeEach(() => {
    clicks.length = 0;
    // Capture the synthesised anchor click instead of navigating.
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      clicks.push(this);
    });
    fetchSpy = vi.spyOn(globalThis, "fetch");
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  function openSettings() {
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
  }

  it("mints a grant and saves it under the server filename", async () => {
    routeGet({ srv: released });
    mockApi.post.mockResolvedValue({
      download_url: GRANT_URL,
      expires_at: "2026-07-27T04:00:30Z",
    });
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.export") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledWith(GRANT_PATH));
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(clicks[0].getAttribute("href")).toBe(GRANT_URL);
    // The `download` attribute names the file without waiting for the
    // response's Content-Disposition.
    expect(clicks[0].download).toBe("survival.zip");
    expect(
      await screen.findByText(t("serverDetail.exportStarted")),
    ).toBeInTheDocument();
    // The page never reads the ZIP body: only the browser fetches the grant
    // URL.
    expect(mockDownload.downloadFile).not.toHaveBeenCalled();
    expect(fetchedUrls()).not.toContain(GRANT_URL);
    expect(fetchedUrls().filter((url) => url.includes("?grant="))).toEqual([]);
  });

  it("disables the export button while the mint is in flight", async () => {
    routeGet({ srv: released });
    let settleMint: (grant: { download_url: string }) => void = () => {};
    mockApi.post.mockReturnValue(
      new Promise<{ download_url: string }>((resolve) => {
        settleMint = resolve;
      }),
    );
    renderPage();

    await screen.findByText("survival");
    const button = screen.getByRole("button", {
      name: t("serverDetail.export"),
    });
    fireEvent.click(button);

    // A second click must not mint a second grant.
    await waitFor(() => expect(button).toBeDisabled());
    fireEvent.click(button);
    expect(mockApi.post).toHaveBeenCalledTimes(1);

    settleMint({ download_url: GRANT_URL });
    await waitFor(() => expect(button).toBeEnabled());
    expect(clicks).toHaveLength(1);
  });

  it("shows the unsettled toast when the actions-bar mint 409s, and saves nothing", async () => {
    routeGet({ srv: released });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_unsettled" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.export") }),
    );

    expect(
      await screen.findByText(t("serverDetail.error.unsettled")),
    ).toBeInTheDocument();
    expect(clicks).toHaveLength(0);
  });

  it.each([
    [
      "storage_unavailable",
      "serverDetail.exportStorageUnavailable",
      "dashboard.lifecycle.storageUnavailable",
    ],
    [
      "seed_failed",
      "serverDetail.exportSeedFailed",
      "dashboard.lifecycle.seedFailed",
    ],
    [
      "bedrock_port_range_exhausted",
      "serverDetail.exportNoBedrockPort",
      "dashboard.lifecycle.noBedrockPort",
    ],
  ] as const)(
    "names the export, not a start, when the actions-bar mint answers 503 %s (#4885, #5846)",
    async (reason, message, startMessage) => {
      routeGet({ srv: released });
      mockApi.post.mockRejectedValue(new ApiError(503, { reason }));
      renderPage();

      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.export") }),
      );

      expect(await screen.findByText(t(message))).toBeInTheDocument();
      expect(screen.queryByText(t(startMessage))).not.toBeInTheDocument();
      expect(clicks).toHaveLength(0);
    },
  );

  it("routes a mint 403 through the permission glue, and saves nothing", async () => {
    routeGet({ srv: released });
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "file:read" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.export") }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "file:read" }),
      ),
    ).toBeInTheDocument();
    expect(clicks).toHaveLength(0);
  });

  it("mints a grant from the danger-zone export button too", async () => {
    routeGet({ srv: released });
    mockApi.post.mockResolvedValue({
      download_url: GRANT_URL,
      expires_at: "2026-07-27T04:00:30Z",
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.danger.exportButton"),
      }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalledWith(GRANT_PATH));
    await waitFor(() => expect(clicks).toHaveLength(1));
    expect(clicks[0].getAttribute("href")).toBe(GRANT_URL);
    expect(clicks[0].download).toBe("survival.zip");
    expect(mockDownload.downloadFile).not.toHaveBeenCalled();
  });

  it("shows the unsettled toast when the danger-zone mint 409s", async () => {
    routeGet({ srv: released });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_unsettled" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.danger.exportButton"),
      }),
    );

    expect(
      await screen.findByText(t("serverDetail.error.unsettled")),
    ).toBeInTheDocument();
    expect(clicks).toHaveLength(0);
  });

  it.each(
    (["actions-bar", "danger-zone"] as const).flatMap((surface) =>
      (
        [
          // A descriptor past the 2 MiB the import reads.
          ["export_metadata_too_large", "serverDetail.exportMetadataTooLarge"],
          // More schedules than the import re-creates.
          ["export_too_many_schedules", "serverDetail.exportTooManySchedules"],
          // A zip past the import's member or byte cap.
          ["export_too_many_files", "serverDetail.exportTooManyFiles"],
          ["export_too_large", "serverDetail.exportTooLarge"],
        ] as const
      ).map(([reason, key]) => [surface, reason, key] as const),
    ),
  )(
    "says why when the %s mint refuses an archive the import would refuse (%s)",
    async (surface, reason, key) => {
      routeGet({ srv: released });
      mockApi.post.mockRejectedValue(new ApiError(409, { reason }));
      renderPage();

      await screen.findByText("survival");
      if (surface === "danger-zone") {
        openSettings();
      }
      fireEvent.click(
        screen.getByRole("button", {
          name: t(
            surface === "danger-zone"
              ? "serverDetail.danger.exportButton"
              : "serverDetail.export",
          ),
        }),
      );

      // A text query reads the message's line breaks as spaces.
      expect(
        await screen.findByText(t(key).replaceAll("\n", " ")),
      ).toBeInTheDocument();
      expect(clicks).toHaveLength(0);
    },
  );

  it("mints no grant on render — only on click", async () => {
    routeGet({ srv: released });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    expect(mockApi.post).not.toHaveBeenCalled();
    expect(clicks).toHaveLength(0);
  });

  it("disables export while the server is running", async () => {
    routeGet({ srv: { observed_state: "running" } });
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.getByRole("button", { name: t("serverDetail.export") }),
    ).toBeDisabled();
  });

  // A stop holds its Worker until the final snapshot settles, and the API
  // refuses the export grant until the release (409 server_assigned): both
  // Exports are held, with the reason.
  describe("a stopped server its Worker still holds", () => {
    const held = { ...released, assigned_worker_id: "worker-a" };

    it("holds the actions-bar Export with the reason", async () => {
      routeGet({ srv: held });
      renderPage();

      await screen.findByText("survival");
      const button = screen.getByRole("button", {
        name: t("serverDetail.export"),
      });
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(t("common.serverAssigned"));
    });

    it("holds the danger-zone Export with the reason", async () => {
      routeGet({ srv: held });
      renderPage();

      await screen.findByText("survival");
      openSettings();
      const button = screen.getByRole("button", {
        name: t("serverDetail.danger.exportButton"),
      });
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(t("common.serverAssigned"));
    });
  });

  // The cache can still show the server released when the API finds it
  // assigned: the actions-bar mint names the hold, not a state change.
  it("toasts the release reason when the actions-bar mint answers 409 server_assigned", async () => {
    routeGet({ srv: released });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "server_assigned" }),
    );
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.export") }),
    );

    expect(
      (await screen.findByText(t("common.serverAssigned"))).closest(".toast"),
    ).not.toBeNull();
    expect(clicks).toHaveLength(0);
  });

  it("hides export when the caller lacks file:read", async () => {
    mockCan = (code) => code !== "file:read";
    routeGet({ srv: { observed_state: "stopped" } });
    renderPage();

    await screen.findByText("survival");
    expect(
      screen.queryByRole("button", { name: t("serverDetail.export") }),
    ).not.toBeInTheDocument();
  });
});

describe("ServerDetailPage settings", () => {
  // Install the mock socket so the events client stays "connected" and never
  // fires onDown -> invalidate, which would refetch the detail query and
  // consume the port-check mockResolvedValueOnce out from under the test.
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  function openSettings() {
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
  }

  it("renders name, port, read-only backend and config rows from the server", async () => {
    routeGet({ srv: { config: { "max-players": "20", difficulty: "hard" } } });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(screen.getByDisplayValue("survival")).toBeInTheDocument();
    expect(screen.getByDisplayValue("25565")).toBeInTheDocument();
    expect(screen.getByDisplayValue("max-players")).toBeInTheDocument();
    expect(screen.getByDisplayValue("hard")).toBeInTheDocument();
  });

  it("hides the game-port control in relay mode (#1002)", async () => {
    // A non-null join_hostname signals relay mode: players join port-less, so
    // the port is internal plumbing the API manages and the control is hidden.
    routeGet({ srv: { join_hostname: "survival.mc.example.com" } });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(
      screen.queryByLabelText(t("serverDetail.settings.gamePort")),
    ).toBeNull();
    expect(
      screen.getByLabelText(t("serverDetail.settings.slug")),
    ).toBeInTheDocument();
  });

  it("shows the game-port control in direct mode (relay off, #1002)", async () => {
    routeGet({ srv: { join_hostname: null } });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(
      screen.getByLabelText(t("serverDetail.settings.gamePort")),
    ).toBeInTheDocument();
  });

  it("omits game_port from the PATCH body in relay mode (#1002)", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        join_hostname: "survival.mc.example.com",
        config: { motd: "hi" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const [, init] = mockApi.patch.mock.calls[0];
    expect(JSON.parse(init.body).game_port).toBeUndefined();
  });

  it("checks port availability on blur and shows the taken hint", async () => {
    // Route by path so that the resource-pack assignment query and the meta
    // query don't consume the port-check response.
    const srv = server({ observed_state: "stopped" });
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/resource-pack")) {
        // "No pack assigned" is a 200 with a null body, not a 404.
        return Promise.resolve(null);
      }
      if (path === "/api/meta") {
        return Promise.resolve(meta());
      }
      if (path.startsWith("/api/ports/check/")) {
        return Promise.resolve({
          port: 25570,
          in_range: true,
          available: false,
        });
      }
      return Promise.resolve(srv);
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    const portInput = screen.getByDisplayValue("25565");
    fireEvent.change(portInput, { target: { value: "25570" } });
    fireEvent.blur(portInput);

    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith("/api/ports/check/25570"),
    );
    expect(
      await screen.findByText(t("serverDetail.port.taken")),
    ).toBeInTheDocument();
  });

  it("ignores a stale out-of-order port-check response (#1592)", async () => {
    // Two blurs in quick succession on different ports, whose checks resolve in
    // the reverse order: the stale "taken" verdict for 25570 must not clobber
    // the current "available" one for 25571.
    const srv = server({ observed_state: "stopped" });
    let resolveFirst: (v: unknown) => void = () => {};
    let resolveSecond: (v: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/resource-pack")) {
        // "No pack assigned" is a 200 with a null body, not a 404.
        return Promise.resolve(null);
      }
      if (path === "/api/meta") {
        return Promise.resolve(meta());
      }
      if (path === "/api/ports/check/25570") {
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      }
      if (path === "/api/ports/check/25571") {
        return new Promise((resolve) => {
          resolveSecond = resolve;
        });
      }
      return Promise.resolve(srv);
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    const portInput = screen.getByDisplayValue("25565");
    fireEvent.change(portInput, { target: { value: "25570" } });
    fireEvent.blur(portInput);
    fireEvent.change(portInput, { target: { value: "25571" } });
    fireEvent.blur(portInput);

    // The second request resolves first.
    resolveSecond({ port: 25571, in_range: true, available: true });
    expect(
      await screen.findByText(t("serverDetail.port.available")),
    ).toBeInTheDocument();

    resolveFirst({ port: 25570, in_range: true, available: false });
    await waitFor(() =>
      expect(
        screen.getByText(t("serverDetail.port.available")),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText(t("serverDetail.port.taken"))).toBeNull();
  });

  it("saves name + port + config round-trip via PATCH", async () => {
    routeGet({ srv: { observed_state: "stopped", config: { motd: "hi" } } });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("survival"), {
      target: { value: "renamed" },
    });
    fireEvent.change(screen.getByDisplayValue("25565"), {
      target: { value: "25570" },
    });
    fireEvent.change(screen.getByDisplayValue("hi"), {
      target: { value: "bye" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const [path, init] = mockApi.patch.mock.calls[0];
    expect(path).toBe(`/api/communities/${CID}/servers/${SID}`);
    expect(JSON.parse(init.body)).toEqual({
      name: "renamed",
      game_port: 25570,
      config: { motd: "bye" },
      expected_config: { motd: "hi" },
    });
  });

  it("edits the motd override in the MOTD editor and saves it (#1655)", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { motd: "§aSakura SMP\n§7open daily", "white-list": "true" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    expect(screen.getByDisplayValue("motd")).toBeInTheDocument();
    const box = screen.getByRole("textbox", {
      name: t("motd.label"),
    }) as HTMLTextAreaElement;
    expect(box).toHaveValue("Sakura SMP\nopen daily");
    box.setSelectionRange(7, 10);
    fireEvent.select(box);
    fireEvent.click(screen.getByRole("button", { name: t("motd.color.gold") }));
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    expect(JSON.parse(mockApi.patch.mock.calls[0][1].body).config).toEqual({
      motd: "§aSakura §6SMP§r\n§7open daily",
      "white-list": "true",
    });
  });

  it("leaves an untouched MOTD out of the PATCH body (#1655, #2825)", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { motd: "§a§aSakura§r" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    // Viewing it in either mode writes nothing back.
    fireEvent.click(screen.getByRole("button", { name: t("motd.raw") }));
    fireEvent.click(screen.getByRole("button", { name: t("motd.raw") }));
    fireEvent.change(screen.getByDisplayValue("survival"), {
      target: { value: "renamed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    expect(JSON.parse(mockApi.patch.mock.calls[0][1].body)).toEqual({
      name: "renamed",
    });
  });

  // A MOTD that is wholly a JSON literal is still text: it is stored as
  // written.
  it.each(['"Welcome to Sakura"', "1.50", "null"])(
    "saves the MOTD %s as the exact string typed (#4782)",
    async (motd) => {
      routeGet({ srv: { observed_state: "stopped" } });
      mockApi.patch.mockResolvedValue(server());
      renderPage();

      await screen.findByText("survival");
      openSettings();
      fireEvent.click(screen.getByRole("button", { name: t("motd.add") }));
      fireEvent.change(screen.getByRole("textbox", { name: t("motd.label") }), {
        target: { value: motd },
      });
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.settings.save") }),
      );

      await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
      expect(JSON.parse(mockApi.patch.mock.calls[0][1].body).config).toEqual({
        motd,
      });
    },
  );

  // server.properties holds text, so a value that reads as JSON is stored as
  // typed too: parsed, a seed beyond 2^53 would be rounded to another one.
  it.each([
    ["level-seed", "1234567890123456789"],
    ["level-seed", "-4172144997902289642"],
    ["level-name", "1.20"],
    [
      "generator-settings",
      '{"layers": [{"block": "minecraft:bedrock", "height": 1}], "features": true}',
    ],
  ])(
    "saves the %s override %s as the exact text typed (#4918, #5845)",
    async (key, value) => {
      routeGet({ srv: { observed_state: "stopped", config: {} } });
      mockApi.patch.mockResolvedValue(server());
      renderPage();

      await screen.findByText("survival");
      openSettings();
      fireEvent.click(
        screen.getByRole("button", {
          name: t("serverDetail.settings.configAdd"),
        }),
      );
      fireEvent.change(
        screen.getByLabelText(t("serverDetail.settings.configKey")),
        { target: { value: key } },
      );
      fireEvent.change(
        screen.getByLabelText(t("serverDetail.settings.configValue")),
        { target: { value } },
      );
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.settings.save") }),
      );

      await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
      expect(JSON.parse(mockApi.patch.mock.calls[0][1].body).config).toEqual({
        [key]: value,
      });
    },
  );

  // The same reason refuses an override the platform manages and a file some
  // Java would misread, and each has its own remedy.
  it.each([
    ["server-port", t("common.managedOverride", { key: "server-port" })],
    ["resource-pack", t("serverDetail.error.platformManagedKey")],
  ])(
    "says what to fix when a save is refused for %s (#5856)",
    async (key, message) => {
      routeGet({
        srv: { observed_state: "stopped", config: { "server-port": "1" } },
      });
      mockApi.patch.mockRejectedValue(
        new ApiError(422, { reason: "platform_managed_key", key }),
      );
      renderPage();

      await screen.findByText("survival");
      openSettings();
      fireEvent.change(screen.getByDisplayValue("1"), {
        target: { value: "26000" },
      });
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.settings.save") }),
      );
      expect(await screen.findByText(message)).toBeInTheDocument();
    },
  );

  it("saves an edited override as the exact text typed (#5845)", async () => {
    routeGet({
      srv: { observed_state: "stopped", config: { "level-name": "1.20" } },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("1.20"), {
      target: { value: "1.30" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    expect(JSON.parse(mockApi.patch.mock.calls[0][1].body).config).toEqual({
      "level-name": "1.30",
    });
  });

  it("omits an unchanged game_port from the PATCH body (#4002)", async () => {
    // A port in the body makes the edit one that needs the server at rest, so
    // an unchanged port is left out, as an unchanged name is: a safe-keys-only
    // edit of a running server then passes.
    routeGet({
      srv: {
        observed_state: "running",
        config: { motd: "hi", snapshot_interval_seconds: 600 },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("600"), {
      target: { value: "900" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const [, init] = mockApi.patch.mock.calls[0];
    expect(JSON.parse(init.body)).toEqual({
      config: { motd: "hi", snapshot_interval_seconds: 900 },
      expected_config: { motd: "hi", snapshot_interval_seconds: 600 },
    });
  });

  it("omits an unchanged config from the PATCH body (#2825)", async () => {
    // A save that sends the config writes its overrides into server.properties
    // over a value the console wrote there (/whitelist writes white-list), so
    // a rename alone leaves the config out.
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { "white-list": "true", memory_limit_mb: 2048 },
        memory_limit_mb: 2048,
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("survival"), {
      target: { value: "renamed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const [, init] = mockApi.patch.mock.calls[0];
    expect(JSON.parse(init.body)).toEqual({ name: "renamed" });
  });

  // A stop holds its Worker until the final snapshot settles, and the API
  // refuses a save that rewrites server.properties until the release (409
  // server_assigned): Save is held, with the reason.
  describe("a stopped server its Worker still holds", () => {
    const held = {
      observed_state: "stopped",
      desired_state: "stopped",
      assigned_worker_id: "worker-a",
    };

    function saveButton() {
      return screen.getByRole("button", {
        name: t("serverDetail.settings.save"),
      });
    }

    it("holds Save with the reason", async () => {
      routeGet({ srv: held });
      renderPage();

      await screen.findByText("survival");
      openSettings();
      expect(saveButton()).toBeDisabled();
      expect(saveButton()).toHaveAccessibleDescription(
        t("common.serverAssigned"),
      );
    });

    // A refusal hold has no bound, so its reason names the refusal.
    it.each(["busy", "unavailable"] as const)(
      "words Save's and Delete's hold by a %s refusal",
      async (refusal) => {
        routeGet({ srv: { ...held, final_snapshot_refusal: refusal } });
        renderPage();

        await screen.findByText("survival");
        openSettings();
        const reason = t(`common.serverHeld.${refusal}`);
        expect(saveButton()).toBeDisabled();
        expect(saveButton()).toHaveAccessibleDescription(reason);
        const remove = screen.getByRole("button", {
          name: t("serverDetail.danger.deleteButton"),
        });
        expect(remove).toBeDisabled();
        expect(remove).toHaveAccessibleDescription(reason);
      },
    );

    // A running server is assigned too, but waiting for a release is not its
    // remedy: Save stays offered, as a safe-keys-only edit passes.
    it("keeps Save offered while the server runs", async () => {
      routeGet({ srv: { assigned_worker_id: "worker-a" } });
      renderPage();

      await screen.findByText("survival");
      openSettings();
      expect(saveButton()).toBeEnabled();
      expect(
        screen.queryByText(t("common.serverAssigned")),
      ).not.toBeInTheDocument();
    });

    it("frees Save on the release frame", async () => {
      routeGet({ srv: held });
      renderPage();

      await screen.findByText("survival");
      openSettings();
      expect(saveButton()).toBeDisabled();

      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", { assigned_worker_id: null }),
        );
      });

      // The frame alone frees it: every REST read still answers worker-a.
      await waitFor(() => expect(saveButton()).toBeEnabled());
      expect(
        screen.queryByText(t("common.serverAssigned")),
      ).not.toBeInTheDocument();
    });
  });

  // A save shows the server its PATCH answers with, before any refetch.
  describe("a save's response", () => {
    const atRest = {
      desired_state: "stopped",
      observed_state: "stopped",
      assigned_worker_id: null,
    };

    // Answer the first server read; hold every later one until its entry in
    // the returned list is called with the server to answer.
    function holdRefetches(srv: Record<string, unknown>) {
      const held: ((body: unknown) => void)[] = [];
      routeGet({ srv });
      const get = mockApi.get.getMockImplementation() as (
        path: string,
      ) => Promise<unknown>;
      let reads = 0;
      mockApi.get.mockImplementation((path: string) => {
        if (!path.endsWith(`/servers/${SID}`)) {
          return get(path);
        }
        reads += 1;
        return reads === 1
          ? get(path)
          : new Promise((resolve) => {
              held.push(resolve);
            });
      });
      return held;
    }

    // Hold the PATCH until the returned function answers it.
    function holdPatch() {
      let respond: (body: unknown) => void = () => {};
      mockApi.patch.mockReturnValue(
        new Promise((resolve) => {
          respond = resolve;
        }),
      );
      return (body: unknown) => act(async () => respond(body));
    }

    const heading = (name: string) =>
      screen.findByRole("heading", { level: 1, name });

    async function rename() {
      openSettings();
      fireEvent.change(screen.getByDisplayValue("survival"), {
        target: { value: "typed" },
      });
      fireEvent.click(
        screen.getByRole("button", { name: t("serverDetail.settings.save") }),
      );
      await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    }

    it("shows the name and the config it carries while the refetch is held", async () => {
      const held = holdRefetches({ ...atRest, config: { difficulty: "easy" } });
      mockApi.patch.mockResolvedValue(
        server({ ...atRest, name: "renamed", config: { difficulty: "hard" } }),
      );
      renderPage();

      await heading("survival");
      await rename();

      expect(await heading("renamed")).toBeInTheDocument();
      expect(screen.getByDisplayValue("hard")).toBeInTheDocument();
      // The refetch is still sent, in the background.
      expect(held).toHaveLength(1);
    });

    it("does not overwrite a frame newer than its request", async () => {
      holdRefetches(atRest);
      const respond = holdPatch();
      renderPage();

      await heading("survival");
      await rename();
      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", { state: "crashed" }),
        );
      });
      await respond(server({ ...atRest, name: "renamed" }));

      expect(await heading("renamed")).toBeInTheDocument();
      expect(
        screen.getByText(t("dashboard.state.crashed"), { selector: ".pill" }),
      ).toBeInTheDocument();
    });

    it("is not overwritten by a read in flight since before it", async () => {
      const held = holdRefetches(atRest);
      const respond = holdPatch();
      const { queryClient } = renderPage();

      await heading("survival");
      act(() => {
        queryClient.invalidateQueries({ queryKey: serverKey(CID, SID) });
      });
      await rename();
      await respond(server({ ...atRest, name: "renamed" }));
      await heading("renamed");
      await act(async () => held[0](server(atRest)));

      expect(queryClient.getQueryData(serverKey(CID, SID))).toMatchObject({
        name: "renamed",
      });
    });
  });

  it("adds and removes config rows", async () => {
    routeGet({ srv: { observed_state: "stopped", config: {} } });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.settings.configAdd"),
      }),
    );
    const keyInputs = screen.getAllByLabelText(
      t("serverDetail.settings.configKey"),
    );
    fireEvent.change(keyInputs[keyInputs.length - 1], {
      target: { value: "view-distance" },
    });
    const valueInputs = screen.getAllByLabelText(
      t("serverDetail.settings.configValue"),
    );
    fireEvent.change(valueInputs[valueInputs.length - 1], {
      target: { value: "10" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ "view-distance": "10" });
  });

  it("preserves an untouched non-string config value when another key is renamed", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { snapshot_interval_seconds: 3600, motd: "hi" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("motd"), {
      target: { value: "greeting" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ snapshot_interval_seconds: 3600, greeting: "hi" });
    expect(typeof config.snapshot_interval_seconds).toBe("number");
  });

  it("preserves the original value type when only a row's key is renamed (#791)", async () => {
    // A string value that parses as a JSON literal ("12") must stay a string
    // when only the key is renamed.
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { motd: "12" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("motd"), {
      target: { value: "greeting" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ greeting: "12" });
    expect(typeof config.greeting).toBe("string");
  });

  it("sends an edited integer config value as a number", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { snapshot_interval_seconds: 3600 },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("3600"), {
      target: { value: "7200" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ snapshot_interval_seconds: 7200 });
    expect(typeof config.snapshot_interval_seconds).toBe("number");
  });

  it("hides the system-managed resolved_jar_sha256 key from the overrides editor", async () => {
    routeGet({
      srv: {
        config: { resolved_jar_sha256: "abc123", motd: "hi" },
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(screen.getByDisplayValue("motd")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("resolved_jar_sha256")).toBeNull();
    expect(screen.queryByDisplayValue("abc123")).toBeNull();
  });

  it("preserves the hidden resolved_jar_sha256 key on save", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        config: { resolved_jar_sha256: "abc123", motd: "hi" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("hi"), {
      target: { value: "bye" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    // The user only edited `motd`, but the system-managed key round-trips
    // untouched rather than being dropped from the replaced config blob.
    expect(config).toEqual({ resolved_jar_sha256: "abc123", motd: "bye" });
  });

  // The reason → message table lives in
  // serverSettingsErrorPresentation.test.ts; these pin the save wiring.
  it("toasts a mapped save failure and keeps the edited form", async () => {
    routeGet({ srv: { observed_state: "running" } });
    mockApi.patch.mockRejectedValue(
      new ApiError(409, { reason: "server_not_stopped" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("survival"), {
      target: { value: "renamed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    expect(
      (await screen.findByText(t("serverDetail.error.notStopped"))).closest(
        ".toast",
      ),
    ).not.toBeNull();
    expect(screen.getByDisplayValue("renamed")).toBeInTheDocument();
  });

  // An unchanged name is left out: a server stored with a name the rule refuses
  // can still save its other settings, and a safe-keys-only edit is not turned
  // into a rename.
  it("omits the name from the PATCH when it is unchanged", async () => {
    routeGet({ srv: { observed_state: "stopped", config: { motd: "hi" } } });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const body = JSON.parse(mockApi.patch.mock.calls[0][1].body);
    expect(body).not.toHaveProperty("name");
  });

  // A cleared name is refused with the same reason as a control character, so
  // the toast has to name both remedies.
  it("toasts a blank-name save with the remedy for a blank name", async () => {
    routeGet({ srv: { observed_state: "stopped" } });
    mockApi.patch.mockRejectedValue(
      new ApiError(422, { reason: "invalid_server_name" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("survival"), {
      target: { value: "" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    const toast = await screen.findByText(
      t("serverDetail.error.invalidServerName"),
    );
    expect(toast.closest(".toast")).not.toBeNull();
    expect(toast.textContent).toMatch(/blank/);
  });

  // A name is at most 100 characters. A server stored with a longer name still
  // saves its other settings, as the name is sent only when changed.
  it("blocks the save of a changed name over 100 characters", async () => {
    const stored = "s".repeat(101);
    routeGet({ srv: { observed_state: "stopped", name: stored } });
    renderPage();

    await screen.findAllByText(stored);
    openSettings();
    const input = screen.getByDisplayValue(stored);
    const save = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    const tooLong = t("serverDetail.settings.nameTooLong", { max: 100 });
    expect(save).toBeEnabled();
    expect(screen.queryByText(tooLong)).toBeNull();

    fireEvent.change(input, { target: { value: "a".repeat(101) } });
    expect(screen.getByText(tooLong)).toBeInTheDocument();
    expect(save).toBeDisabled();
    fireEvent.click(save);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("routes a save 403 through the permission glue, not the mapper", async () => {
    routeGet({ srv: { observed_state: "stopped" } });
    mockApi.patch.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "server:update" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "server:update" }),
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(t("serverDetail.error.generic"))).toBeNull();
  });

  it("disables the save button without server:update", async () => {
    mockCan = (code) => code !== "server:update";
    routeGet({ srv: { observed_state: "stopped" } });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    expect(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    ).toBeDisabled();
  });

  it("loads the values someone else saved when a save is refused for them (#5818)", async () => {
    const srv = { observed_state: "stopped" };
    const old = { ...srv, config: { difficulty: "easy" }, cpu_millis: null };
    routeGet({ srv: old });
    renderPage();
    await screen.findByText("survival");
    openSettings();
    fireEvent.change(
      screen.getByLabelText(t("serverDetail.settings.cpuAllocation")),
      { target: { value: "1500" } },
    );

    routeGet({ srv: { ...old, config: { difficulty: "hard" } } });
    mockApi.patch.mockRejectedValueOnce(
      new ApiError(409, { reason: "config_changed" }),
    );
    const save = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    fireEvent.click(save);

    expect(
      await screen.findByText(t("serverDetail.error.configChanged")),
    ).toBeInTheDocument();
    expect(await screen.findByDisplayValue("hard")).toBeInTheDocument();
    expect(screen.getByDisplayValue("1500")).toBeInTheDocument();

    mockApi.patch.mockResolvedValueOnce(server(srv));
    fireEvent.click(save);
    await waitFor(() => expect(mockApi.patch).toHaveBeenCalledTimes(2));
    expect(
      mockApi.patch.mock.calls.map(([, init]) => JSON.parse(init.body)),
    ).toEqual([
      {
        config: { difficulty: "easy", cpu_millis: 1500 },
        expected_config: { difficulty: "easy" },
      },
      {
        config: { difficulty: "hard", cpu_millis: 1500 },
        expected_config: { difficulty: "hard" },
      },
    ]);
  });

  it("re-syncs form fields when the server prop changes (#1212)", async () => {
    routeGet({
      srv: {
        name: "old-name",
        slug: "old-slug",
        game_port: 25565,
        memory_limit_mb: 1024,
        cpu_millis: 1000,
        config: { motd: "hello" },
        observed_state: "stopped",
      },
    });
    const { queryClient } = renderPage();

    await screen.findByText("old-name");
    openSettings();
    expect(screen.getByDisplayValue("old-name")).toBeInTheDocument();
    expect(screen.getByDisplayValue("25565")).toBeInTheDocument();
    expect(screen.getByDisplayValue("1024")).toBeInTheDocument();
    expect(screen.getByDisplayValue("1000")).toBeInTheDocument();

    routeGet({
      srv: {
        name: "new-name",
        slug: "new-slug",
        game_port: 25570,
        memory_limit_mb: 2048,
        cpu_millis: 1500,
        config: { motd: "bye" },
        observed_state: "stopped",
      },
    });
    await act(() => queryClient.invalidateQueries());

    await waitFor(() =>
      expect(screen.getByDisplayValue("new-name")).toBeInTheDocument(),
    );
    expect(screen.getByDisplayValue("25570")).toBeInTheDocument();
    expect(screen.getByDisplayValue("2048")).toBeInTheDocument();
    expect(screen.getByDisplayValue("1500")).toBeInTheDocument();
    expect(screen.getByDisplayValue("bye")).toBeInTheDocument();
  });

  it("keeps what is typed when a start writes keys the form does not show (#5655)", async () => {
    const srv = { name: "old-name", config: { motd: "hello" } };
    routeGet({ srv });
    const { queryClient } = renderPage();
    await screen.findByText("old-name");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("old-name"), {
      target: { value: "typed" },
    });
    fireEvent.change(
      screen.getByLabelText(t("serverDetail.settings.memoryLimit")),
      { target: { value: "4096" } },
    );

    routeGet({
      srv: {
        ...srv,
        cpu_millis: 1500,
        config: { motd: "hello", resolved_jar_sha256: "aa" },
      },
    });
    await act(() => queryClient.invalidateQueries());

    // Changed elsewhere, so it is loaded.
    expect(await screen.findByDisplayValue("1500")).toBeInTheDocument();
    expect(screen.getByDisplayValue("typed")).toBeInTheDocument();
    expect(screen.getByDisplayValue("4096")).toBeInTheDocument();
  });

  it("keeps what is typed when only the order of the config keys changes (#5655)", async () => {
    const srv = { name: "old-name" };
    routeGet({ srv: { ...srv, config: { pvp: "on", difficulty: "hard" } } });
    const { queryClient } = renderPage();
    await screen.findByText("old-name");
    openSettings();
    fireEvent.change(screen.getByDisplayValue("hard"), {
      target: { value: "typed" },
    });

    routeGet({
      srv: {
        ...srv,
        cpu_millis: 1500,
        config: { difficulty: "hard", pvp: "on", resolved_jar_sha256: "aa" },
      },
    });
    await act(() => queryClient.invalidateQueries());

    expect(await screen.findByDisplayValue("1500")).toBeInTheDocument();
    expect(screen.getByDisplayValue("typed")).toBeInTheDocument();
  });

  it("keeps what is typed while a save runs (#5655)", async () => {
    routeGet({ srv: { name: "old-name" } });
    let answer = (_server: unknown) => {};
    mockApi.patch.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderPage();
    await screen.findByText("old-name");
    openSettings();
    const type = (from: string, to: string) =>
      fireEvent.change(screen.getByDisplayValue(from), {
        target: { value: to },
      });
    type("old-name", "sent");
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );
    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    type("sent", "typed since");
    fireEvent.change(
      screen.getByLabelText(t("serverDetail.settings.memoryLimit")),
      { target: { value: "4096" } },
    );

    routeGet({ srv: { name: "sent" } });
    await act(async () => answer(server({ name: "sent" })));
    expect(await screen.findByText("sent")).toBeInTheDocument();
    expect(screen.getByDisplayValue("typed since")).toBeInTheDocument();
    expect(screen.getByDisplayValue("4096")).toBeInTheDocument();
  });
});

describe("ServerDetailPage settings memory limit", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  function openSettings() {
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
  }

  function memoryInput() {
    return screen.getByLabelText(t("serverDetail.settings.memoryLimit"));
  }

  // A cleared field saves no limit of its own. It runs under the operator max
  // when one is set, and with no limit otherwise: the operator default applies
  // only at create. The placeholder and hint say which.
  it.each([
    {
      setting: "no operator default or max",
      metaOverrides: {},
      placeholder: t("serverDetail.settings.memoryLimitPlaceholderNoLimit"),
      hint: t("serverDetail.settings.memoryLimitHintNoLimit"),
    },
    {
      setting: "an operator default only",
      metaOverrides: { default_memory_limit_mb: 1024 },
      placeholder: t("serverDetail.settings.memoryLimitPlaceholderNoLimit"),
      hint: t("serverDetail.settings.memoryLimitHintNoLimit"),
    },
    {
      setting: "an operator max only",
      metaOverrides: { max_memory_limit_mb: 2048 },
      placeholder: t("serverDetail.settings.memoryLimitPlaceholderMax", {
        max: 2048,
      }),
      hint: t("serverDetail.settings.memoryLimitHintMax", { max: 2048 }),
    },
    {
      setting: "an operator default and max",
      metaOverrides: {
        default_memory_limit_mb: 1024,
        max_memory_limit_mb: 2048,
      },
      placeholder: t("serverDetail.settings.memoryLimitPlaceholderMax", {
        max: 2048,
      }),
      hint: t("serverDetail.settings.memoryLimitHintMax", { max: 2048 }),
    },
  ])(
    "says what a blank limit does with $setting (#4772)",
    async ({ metaOverrides, placeholder, hint }) => {
      routeGet({
        srv: { observed_state: "stopped", memory_limit_mb: null, config: {} },
        meta: metaOverrides,
      });
      const { queryClient } = renderPage();

      await screen.findByText("survival");
      openSettings();
      await waitFor(() =>
        expect(queryClient.getQueryData(["meta"])).toBeDefined(),
      );

      expect(await screen.findByText(hint)).toBeInTheDocument();
      const input = memoryInput() as HTMLInputElement;
      expect(input.value).toBe("");
      expect(input).toHaveAttribute("placeholder", placeholder);
    },
  );

  it("shows the current limit when set", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        memory_limit_mb: 2048,
        config: { memory_limit_mb: 2048 },
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect((memoryInput() as HTMLInputElement).value).toBe("2048");
  });

  it("does not show memory_limit_mb as a raw config override row", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        memory_limit_mb: 2048,
        config: { memory_limit_mb: 2048, motd: "hi" },
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(screen.getByDisplayValue("motd")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("memory_limit_mb")).toBeNull();
  });

  it("saves a set memory limit into the config blob", async () => {
    routeGet({
      srv: { observed_state: "stopped", memory_limit_mb: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(memoryInput(), { target: { value: "2048" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ memory_limit_mb: 2048 });
    expect(typeof config.memory_limit_mb).toBe("number");
  });

  it("omits the key from the config blob when the limit is cleared", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        memory_limit_mb: 2048,
        config: { memory_limit_mb: 2048, motd: "hi" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(memoryInput(), { target: { value: "" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ motd: "hi" });
  });

  it("rejects a below-floor value and blocks the save", async () => {
    routeGet({
      srv: { observed_state: "stopped", memory_limit_mb: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(memoryInput(), { target: { value: "256" } });

    expect(
      await screen.findByText(
        t("serverDetail.settings.memoryLimitRangeNoLimit"),
      ),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("rejects an above-ceiling value and blocks the save", async () => {
    routeGet({
      srv: { observed_state: "stopped", memory_limit_mb: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    const { queryClient } = renderPage();

    await screen.findByText("survival");
    openSettings();

    // Wait for /api/meta to land, so the default ceiling is the one an answer
    // with no operator maximum leaves in place.
    await waitFor(() =>
      expect(queryClient.getQueryData(["meta"])).toBeDefined(),
    );
    fireEvent.change(memoryInput(), { target: { value: "1048577" } });

    expect(
      await screen.findByText(
        t("serverDetail.settings.memoryLimitRangeNoLimit"),
      ),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("rejects a value above the operator-configured ceiling that the default would allow (#1069)", async () => {
    // 8192 is over the configured max of 4096 MiB but under the default 1 TiB
    // ceiling, so only a page that reads the /meta ceiling refuses it.
    routeGet({
      srv: { observed_state: "stopped", memory_limit_mb: null, config: {} },
      meta: { max_memory_limit_mb: 4096 },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(memoryInput(), { target: { value: "8192" } });

    expect(
      await screen.findByText(
        t("serverDetail.settings.memoryLimitRangeMax", { max: 4096 }),
      ),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("rejects a non-integer value and blocks the save", async () => {
    routeGet({
      srv: { observed_state: "stopped", memory_limit_mb: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(memoryInput(), { target: { value: "1024.5" } });

    expect(
      await screen.findByText(
        t("serverDetail.settings.memoryLimitRangeNoLimit"),
      ),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("disables the memory limit field without server:update", async () => {
    mockCan = (code) => code !== "server:update";
    routeGet({ srv: { observed_state: "stopped", memory_limit_mb: 2048 } });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    expect(memoryInput()).toBeDisabled();
  });
});

describe("ServerDetailPage settings CPU allocation", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  function openSettings() {
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
  }

  function cpuInput() {
    return screen.getByLabelText(t("serverDetail.settings.cpuAllocation"));
  }

  it("shows the auto placeholder when the allocation is unset", async () => {
    routeGet({
      srv: { observed_state: "stopped", cpu_millis: null, config: {} },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    const input = cpuInput() as HTMLInputElement;
    expect(input.value).toBe("");
    expect(input).toHaveAttribute(
      "placeholder",
      t("serverDetail.settings.cpuAllocationDefault"),
    );
  });

  it("shows the current allocation when set", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        cpu_millis: 1500,
        config: { cpu_millis: 1500 },
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect((cpuInput() as HTMLInputElement).value).toBe("1500");
  });

  it("does not show cpu_millis as a raw config override row", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        cpu_millis: 1500,
        config: { cpu_millis: 1500, motd: "hi" },
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(screen.getByDisplayValue("motd")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("cpu_millis")).toBeNull();
  });

  it("saves a set CPU allocation into the config blob", async () => {
    routeGet({
      srv: { observed_state: "stopped", cpu_millis: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(cpuInput(), { target: { value: "1500" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ cpu_millis: 1500 });
    expect(typeof config.cpu_millis).toBe("number");
  });

  it("omits the key from the config blob when the allocation is cleared", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        cpu_millis: 1500,
        config: { cpu_millis: 1500, motd: "hi" },
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(cpuInput(), { target: { value: "" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const config = JSON.parse(mockApi.patch.mock.calls[0][1].body).config;
    expect(config).toEqual({ motd: "hi" });
  });

  it("rejects a below-floor value and blocks the save", async () => {
    routeGet({
      srv: { observed_state: "stopped", cpu_millis: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(cpuInput(), { target: { value: "50" } });

    expect(
      await screen.findByText(t("serverDetail.settings.cpuAllocationRange")),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("rejects an above-ceiling value and blocks the save", async () => {
    routeGet({
      srv: { observed_state: "stopped", cpu_millis: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(cpuInput(), { target: { value: "128001" } });

    expect(
      await screen.findByText(t("serverDetail.settings.cpuAllocationRange")),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("rejects a non-integer value and blocks the save", async () => {
    routeGet({
      srv: { observed_state: "stopped", cpu_millis: null, config: {} },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.change(cpuInput(), { target: { value: "1500.5" } });

    expect(
      await screen.findByText(t("serverDetail.settings.cpuAllocationRange")),
    ).toBeInTheDocument();

    // `act` flushes the microtask in which react-query would run the
    // mutationFn, so a save that was sent would show.
    const saveButton = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    await act(async () => {});
    expect(mockApi.patch).not.toHaveBeenCalled();
  });

  it("disables the CPU allocation field without server:update", async () => {
    mockCan = (code) => code !== "server:update";
    routeGet({ srv: { observed_state: "stopped", cpu_millis: 1500 } });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    expect(cpuInput()).toBeDisabled();
  });
});

// The Worker a platform admin pins the server to.
describe("ServerDetailPage settings Worker (#4096)", () => {
  const PIN = "7f3c2a10-0000-4000-8000-000000000001";
  const LISTED = "a1b2c3d4-0000-4000-8000-000000000002";
  const WORKER_PATH = `/api/communities/${CID}/servers/${SID}/worker`;

  function listedWorker(id: string) {
    return {
      id,
      status: "online",
      version: "1.0.0",
      assigned_count: 1,
      registered_at: "2026-12-01T00:00:00Z",
      last_heartbeat_at: "2026-12-01T00:00:00Z",
      capabilities: {
        drivers: ["container"],
        max_servers: 4,
        resources: { cpu_cores: 4, memory_bytes: 8 * 1024 ** 3 },
      },
    };
  }

  // A stopped, released server, so Apply is not held.
  function routeWorker({
    admin,
    pin,
    workers = [listedWorker(LISTED)],
  }: {
    admin: boolean;
    pin: string | null;
    workers?: ReturnType<typeof listedWorker>[];
  }) {
    const srv = server({
      desired_state: "stopped",
      observed_state: "stopped",
      assigned_worker_id: null,
    });
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/users/me") {
        return Promise.resolve({
          id: "u1",
          username: "alice",
          email: "alice@example.com",
          is_platform_admin: admin,
        });
      }
      if (path === "/api/workers") {
        return Promise.resolve({ workers });
      }
      if (path === WORKER_PATH) {
        return Promise.resolve({ worker_id: pin });
      }
      if (path.endsWith("/resource-pack")) {
        return Promise.resolve(null);
      }
      if (path === "/api/meta") {
        return Promise.resolve(meta());
      }
      return Promise.resolve(srv);
    });
  }

  function heading() {
    return t("serverDetail.worker.heading");
  }

  it("shows the section to a platform admin and hides it from a member with server:update", async () => {
    routeWorker({ admin: true, pin: null });
    const admin = renderPage(`/communities/${CID}/servers/${SID}#settings`);
    expect(
      await screen.findByRole("heading", { name: heading() }),
    ).toBeInTheDocument();
    admin.unmount();
    mockApi.get.mockClear();

    // mockCan grants server:update; only the admin flag is missing.
    routeWorker({ admin: false, pin: null });
    renderPage(`/communities/${CID}/servers/${SID}#settings`);
    await screen.findByText(t("serverDetail.resourcePack.none"));
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        "/api/users/me",
        expect.anything(),
      ),
    );
    await act(async () => {});
    expect(screen.queryByRole("heading", { name: heading() })).toBeNull();
    expect(mockApi.get).not.toHaveBeenCalledWith(
      WORKER_PATH,
      expect.anything(),
    );
    expect(mockApi.get).not.toHaveBeenCalledWith(
      "/api/workers",
      expect.anything(),
    );
  });

  it("applies the chosen Worker, Automatic as null, and keeps a pin the fleet does not list", async () => {
    routeWorker({ admin: true, pin: PIN });
    mockApi.put.mockImplementation((_path: string, init: RequestInit) =>
      Promise.resolve(JSON.parse(init.body as string)),
    );
    renderPage(`/communities/${CID}/servers/${SID}#settings`);

    const select = (await screen.findByLabelText(
      t("serverDetail.worker.label"),
    )) as HTMLSelectElement;
    // The pin is missing from /api/workers, and still the selected option.
    expect(select.value).toBe(PIN);
    expect(select.selectedOptions[0].textContent).toBe(
      t("serverDetail.worker.notConnected", { id: "7f3c2a10" }),
    );

    const apply = screen.getByRole("button", {
      name: t("serverDetail.worker.apply"),
    });
    fireEvent.change(select, { target: { value: LISTED } });
    fireEvent.click(apply);
    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    expect(mockApi.put).toHaveBeenLastCalledWith(WORKER_PATH, {
      body: JSON.stringify({ worker_id: LISTED }),
    });

    fireEvent.change(select, { target: { value: "" } });
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.click(apply);
    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(2));
    expect(mockApi.put).toHaveBeenLastCalledWith(WORKER_PATH, {
      body: JSON.stringify({ worker_id: null }),
    });
  });

  // A choice not applied yet whose Worker leaves the list shows as the pin
  // does then, so Apply sends what the select shows.
  it("keeps a pending choice the refetched fleet no longer lists as not connected", async () => {
    routeWorker({ admin: true, pin: null });
    mockApi.put.mockImplementation((_path: string, init: RequestInit) =>
      Promise.resolve(JSON.parse(init.body as string)),
    );
    const { queryClient } = renderPage(
      `/communities/${CID}/servers/${SID}#settings`,
    );
    const select = (await screen.findByLabelText(
      t("serverDetail.worker.label"),
    )) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: LISTED } });

    routeWorker({ admin: true, pin: null, workers: [] });
    await act(() => queryClient.invalidateQueries({ queryKey: ["workers"] }));

    const shown = t("serverDetail.worker.notConnected", { id: "a1b2c3d4" });
    await waitFor(() =>
      expect(select.selectedOptions[0].textContent).toBe(shown),
    );
    expect(select.value).toBe(LISTED);
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.worker.apply") }),
    );
    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    expect(mockApi.put).toHaveBeenLastCalledWith(WORKER_PATH, {
      body: JSON.stringify({ worker_id: LISTED }),
    });
  });

  it("names each status the API defines in Japanese, and an unknown one as sent", async () => {
    const known = apiEnumValues("fleet/domain/entities.py", "WorkerStatus");
    const statuses = [...known, "retired"];
    const idOf = (i: number) => `${i}0000000-0000-4000-8000-000000000000`;
    routeWorker({
      admin: true,
      pin: null,
      workers: statuses.map((status, i) => ({
        ...listedWorker(idOf(i)),
        status,
      })),
    });
    setLanguage("ja");
    try {
      renderPage(`/communities/${CID}/servers/${SID}#settings`);
      const select = (await screen.findByLabelText(
        t("serverDetail.worker.label"),
      )) as HTMLSelectElement;

      // The status is what the option's text holds in the {status} slot.
      const statusShown = (i: number) => {
        const [before, after] = t("serverDetail.worker.option", {
          id: shortId(idOf(i)),
          status: "\0",
          load: "1 / 4",
        }).split("\0");
        const text =
          [...select.options].find((o) => o.value === idOf(i))?.textContent ??
          "";
        expect(text.startsWith(before) && text.endsWith(after)).toBe(true);
        return text.slice(before.length, text.length - after.length);
      };
      known.forEach((_, i) => {
        expect(statusShown(i)).toMatch(
          /[\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Han}]/u,
        );
      });
      expect(statusShown(known.length)).toBe("retired");
    } finally {
      setLanguage("en");
    }
  });
});

describe("ServerDetailPage header addresses (issues #961, #982, #1543)", () => {
  // Display, copy and reset behavior live in ServerAddressBadges.test.tsx; this
  // pins that the header hands the server's addresses to the badges.
  it("wires the server's Java and Bedrock addresses into the header badges", async () => {
    // Joining needs no permission: a caller with no actions still sees them.
    mockCan = () => false;
    mockApi.get.mockResolvedValue(
      server({
        join_hostname: "survival.relay.example.com",
        game_port: 25565,
        bedrock_address: "play.example.com",
        bedrock_port: 19132,
      }),
    );
    renderPage();

    expect(
      await screen.findByRole("button", { name: "survival.relay.example.com" }),
    ).toHaveAttribute("class", "badge copyable");
    expect(
      screen.getByRole("button", {
        name: `${t("dashboard.bedrockLabel")}: play.example.com:19132`,
      }),
    ).toHaveAttribute("class", "badge copyable");
    // Relay mode: the game port appears nowhere in the header.
    expect(screen.queryByText(/25565/)).not.toBeInTheDocument();
  });

  it("shows the Bedrock address once Geyser is enabled on the Plugins tab (#4775)", async () => {
    // The server read answers a Bedrock address only while the server has an
    // enabled Geyser copy, so the header follows a toggle only if the tab
    // refetches that read. The socket never opens, so no stream event refetches
    // it instead.
    const restoreWs = installMockWebSocket();
    let geyserEnabled = false;
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/plugins/validate")) {
        return Promise.resolve({
          missing_deps: [],
          missing_catalog_deps: [],
          version_unsatisfied: [],
          conflicts: [],
          mc_mismatch: [],
        });
      }
      if (path.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (path.endsWith("/plugins")) {
        return Promise.resolve({
          plugins: [
            {
              id: "p1",
              server_id: SID,
              rel_path: "plugins/Geyser-Spigot.jar",
              filename: "Geyser-Spigot.jar",
              display_name: "Geyser-Spigot",
              description: null,
              loader_type: "plugin",
              source: "local",
              source_project_id: null,
              source_version_id: null,
              version_number: "2.4.0",
              checksum_sha512: null,
              size_bytes: 100,
              enabled: geyserEnabled,
              installed_by: null,
              created_at: "2026-06-20T00:00:00Z",
              updated_at: "2026-06-20T00:00:00Z",
              mod_identifier: "Geyser-Spigot",
              side: "server",
            },
          ],
        });
      }
      if (path === "/api/meta") {
        return Promise.resolve(
          meta({ relay_enabled: true, bedrock_enabled: true }),
        );
      }
      return Promise.resolve(
        server({
          desired_state: "stopped",
          observed_state: "stopped",
          assigned_worker_id: null,
          join_hostname: "survival.relay.example.com",
          bedrock_address: geyserEnabled ? "play.example.com" : null,
          bedrock_port: geyserEnabled ? 19132 : null,
        }),
      );
    });
    mockApi.post.mockImplementation((path: string) => {
      if (path.endsWith("/plugins/p1/enable")) {
        geyserEnabled = true;
      }
      return Promise.resolve({});
    });
    try {
      renderPage(`/communities/${CID}/servers/${SID}#plugins`);
      const panel = await screen.findByRole("tabpanel");
      fireEvent.click(
        await within(panel).findByRole("button", { name: t("plugins.enable") }),
      );
      await waitFor(() => expect(geyserEnabled).toBe(true));

      expect(
        await screen.findByRole("button", {
          name: `${t("dashboard.bedrockLabel")}: play.example.com:19132`,
        }),
      ).toBeInTheDocument();
    } finally {
      restoreWs();
    }
  });
});

describe("ServerDetailPage settings slug (issue #961)", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  function openSettings() {
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
  }

  it("hides the slug field when relay is disabled (join_hostname null)", async () => {
    routeGet({ srv: { join_hostname: null, slug: "survival" } });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    // The slug field is aria-labelled.
    expect(
      screen.queryByLabelText(t("serverDetail.settings.slug")),
    ).not.toBeInTheDocument();
  });

  it("shows the slug field when relay is enabled (join_hostname non-null)", async () => {
    routeGet({
      srv: { join_hostname: "survival.relay.example.com", slug: "survival" },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    expect(
      screen.getByLabelText(t("serverDetail.settings.slug")),
    ).toBeInTheDocument();
  });

  it("shows inline error for invalid slug format", async () => {
    routeGet({
      srv: { join_hostname: "survival.relay.example.com", slug: "survival" },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    const slugInput = screen.getByLabelText(t("serverDetail.settings.slug"));
    fireEvent.change(slugInput, { target: { value: "-bad-slug" } });

    expect(
      await screen.findByText(t("serverDetail.settings.slugInvalid")),
    ).toBeInTheDocument();
  });

  it("disables save button when slug is invalid", async () => {
    routeGet({
      srv: { join_hostname: "survival.relay.example.com", slug: "survival" },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();

    const slugInput = screen.getByLabelText(t("serverDetail.settings.slug"));
    fireEvent.change(slugInput, { target: { value: "-bad" } });

    const saveBtn = screen.getByRole("button", {
      name: t("serverDetail.settings.save"),
    });
    expect(saveBtn).toBeDisabled();
  });

  it("includes slug in PATCH when changed", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        join_hostname: "survival.relay.example.com",
        slug: "survival",
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();

    const slugInput = screen.getByLabelText(t("serverDetail.settings.slug"));
    fireEvent.change(slugInput, { target: { value: "new-slug" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const body = JSON.parse(mockApi.patch.mock.calls[0][1].body);
    expect(body.slug).toBe("new-slug");
  });

  it("omits slug from PATCH when unchanged", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        join_hostname: "survival.relay.example.com",
        slug: "survival",
      },
    });
    mockApi.patch.mockResolvedValue(server());
    renderPage();

    await screen.findByText("survival");
    openSettings();
    // The slug field is left as it is.
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    const body = JSON.parse(mockApi.patch.mock.calls[0][1].body);
    expect(body.slug).toBeUndefined();
  });

  it("surfaces a 409 slug_taken error inline on save", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        join_hostname: "survival.relay.example.com",
        slug: "survival",
      },
    });
    mockApi.patch.mockRejectedValue(
      new ApiError(409, { reason: "slug_taken" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();

    const slugInput = screen.getByLabelText(t("serverDetail.settings.slug"));
    fireEvent.change(slugInput, { target: { value: "taken-slug" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.settings.save") }),
    );

    // Scope the wait to the slug field so a duplicate toast cannot stall the
    // query until it auto-dismisses; the no-toast check then runs at once.
    await within(slugInput.closest(".field") as HTMLElement).findByText(
      t("serverDetail.settings.slugTaken"),
    );
    expect(document.querySelector(".toast")).toBeNull();
    expect(slugInput).toHaveValue("taken-slug");
  });
});

describe("ServerDetailPage delete (typed confirm)", () => {
  function openSettings() {
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
  }

  it("deletes after typed confirm and navigates to the dashboard", async () => {
    // At rest with no Worker assigned: the delete the API accepts.
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.danger.deleteButton"),
      }),
    );

    const confirm = screen.getByRole("button", {
      name: t("serverDetail.delete.confirm"),
    });
    expect(confirm).toBeDisabled();
    fireEvent.change(screen.getByPlaceholderText("survival"), {
      target: { value: "survival" },
    });
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}`,
      ),
    );
    await waitFor(() =>
      expect(navigateMock).toHaveBeenCalledWith(`/communities/${CID}`, {
        flushSync: true,
      }),
    );
  });

  // Confirm the delete of a cached server, and hold its answer.
  async function confirmDelete() {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
    });
    let answer = () => {};
    mockApi.delete.mockReturnValue(
      new Promise<void>((resolve) => {
        answer = resolve;
      }),
    );
    const { queryClient, unmount } = renderPage();
    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.danger.deleteButton"),
      }),
    );
    fireEvent.change(screen.getByPlaceholderText("survival"), {
      target: { value: "survival" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.delete.confirm") }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    return { queryClient, unmount, answer };
  }
  const read = (queryClient: QueryClient) =>
    act(async () => {
      await queryClient.refetchQueries({ queryKey: serverKey(CID, SID) });
      await new Promise((resolve) => setTimeout(resolve, 5));
    });

  it("keeps no copy of a deleted server once its page is left (#5534)", async () => {
    const { queryClient, answer } = await confirmDelete();
    answer();

    await waitFor(() =>
      expect(queryClient.getQueryData(serverKey(CID, SID))).toBeUndefined(),
    );
  });

  it("leaves the page for the dashboard at the end of a delete, only while it is open (#5587)", async () => {
    const toDashboard = [`/communities/${CID}`, { flushSync: true }];
    const left = await confirmDelete();
    left.unmount();
    left.answer();
    await waitFor(() =>
      expect(
        left.queryClient.getQueryData(serverKey(CID, SID)),
      ).toBeUndefined(),
    );
    expect(navigateMock).not.toHaveBeenCalledWith(...toDashboard);

    // Another tab of the page is still the page.
    const open = await confirmDelete();
    fireEvent.click(
      screen.getByRole("tab", {
        name: t("serverDetail.tab.overview"),
        hidden: true,
      }),
    );
    open.answer();
    await waitFor(() =>
      expect(navigateMock).toHaveBeenCalledWith(...toDashboard),
    );
  });

  it("does not say not found when a read finds the server gone during its delete (#5534)", async () => {
    const { queryClient, answer } = await confirmDelete();
    const notFound = vi.fn();
    const observer = new MutationObserver(() => {
      if (screen.queryByText(t("serverDetail.notFound.title"))) notFound();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    mockApi.get.mockRejectedValue(new ApiError(404, {}));
    await read(queryClient);
    expect(screen.getAllByText("survival")).not.toHaveLength(0);

    await act(async () => answer());
    await screen.findByText(t("serverDetail.deleted"));
    await waitFor(() => expect(screen.queryByText("survival")).toBeNull());
    observer.disconnect();
    expect(notFound).not.toHaveBeenCalled();
  });

  it("shows a cached server as gone from a 404 until a read succeeds (#5534)", async () => {
    routeGet({});
    const { queryClient } = renderPage();
    await screen.findByText("survival");
    const key = serverKey(CID, SID);
    const expectGone = () => {
      expect(
        screen.getByText(t("serverDetail.notFound.title")),
      ).toBeInTheDocument();
      expect(screen.queryByText("survival")).toBeNull();
    };

    mockApi.get.mockRejectedValue(new ApiError(404, {}));
    await read(queryClient);
    expectGone();

    // A live frame patches the cached server.
    await act(async () => {
      queryClient.setQueryData(key, server({ observed_state: "stopping" }));
      await new Promise((resolve) => setTimeout(resolve, 5));
    });
    expectGone();

    mockApi.get.mockRejectedValue(new ApiError(500, {}));
    await read(queryClient);
    expectGone();

    // The socket's last refusal resets the query, which reads again.
    mockApi.get.mockReturnValue(new Promise(() => {}));
    await act(async () => {
      void queryClient.resetQueries({ queryKey: key });
      await new Promise((resolve) => setTimeout(resolve, 5));
    });
    expectGone();

    routeGet({});
    await act(() => queryClient.cancelQueries({ queryKey: key }));
    await read(queryClient);
    expect(await screen.findByText("survival")).toBeInTheDocument();
  });

  it("does not show a gone server's cached copy on a later visit (#5567)", async () => {
    const restoreWs = installMockWebSocket();
    routeGet({});
    const { queryClient, unmount } = renderPage();
    await screen.findByText("survival");
    act(() => MockWebSocket.last().open());

    mockApi.get.mockRejectedValue(new ApiError(404, {}));
    await read(queryClient);
    // The API has not closed the socket yet.
    act(() =>
      MockWebSocket.last().message(
        serverFrame("status", { state: "stopping" }),
      ),
    );
    unmount();

    mockApi.get.mockRejectedValue(new ApiError(500, {}));
    renderPage(undefined, queryClient);
    await read(queryClient);
    expect(
      screen.getByText(t("serverDetail.notFound.title")),
    ).toBeInTheDocument();
    expect(screen.queryByText("survival")).toBeNull();
    restoreWs();
  });

  it("hides the delete control without server:delete", async () => {
    mockCan = (code) => code !== "server:delete";
    routeGet({ srv: { observed_state: "stopped" } });
    renderPage();

    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
    );
    expect(
      screen.queryByRole("button", {
        name: t("serverDetail.danger.deleteButton"),
      }),
    ).not.toBeInTheDocument();
  });

  // A stop holds its Worker until the final snapshot and the release, and the
  // API refuses a delete until then (409 server_assigned): Delete is shown
  // disabled, with the reason.
  it("holds Delete with the reason while a Worker is assigned", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: "worker-a",
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    const remove = screen.getByRole("button", {
      name: t("serverDetail.danger.deleteButton"),
    });
    expect(remove).toBeDisabled();
    expect(remove).toHaveAccessibleDescription(
      t("serverDetail.danger.deleteAwaitsRelease"),
    );
  });

  // A start the reconciler has yet to place: no Worker is assigned, but the
  // running intent keeps the server from being at rest, and the API refuses a
  // delete (409 server_not_stopped). Delete is shown disabled, with the reason.
  it("holds Delete with the reason under a running intent with no Worker", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "running",
        assigned_worker_id: null,
      },
    });
    renderPage();

    await screen.findByText("survival");
    openSettings();
    const remove = screen.getByRole("button", {
      name: t("serverDetail.danger.deleteButton"),
    });
    expect(remove).toBeDisabled();
    expect(remove).toHaveAccessibleDescription(
      t("serverDetail.danger.deleteNotAtRest"),
    );
  });

  // A server released without a confirmed final save may have its newest world
  // only on the host that held it, and the delete packs the stored world and
  // removes that host's copy. The dialog says so only while the failure is
  // recorded.
  it.each([
    ["en", "transfer_failed", true],
    ["en", null, false],
    ["ja", "transfer_failed", true],
    ["ja", null, false],
  ] as const)(
    "says the delete loses the changes since the last snapshot only while the final save is unconfirmed (%s, %s)",
    async (language, failure, warns) => {
      routeGet({
        srv: {
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: null,
          final_snapshot_failure: failure,
          final_snapshot_failed_worker_id: failure === null ? null : "worker-a",
        },
      });
      setLanguage(language);
      try {
        renderPage();
        await screen.findByText("survival");
        openSettings();
        fireEvent.click(
          screen.getByRole("button", {
            name: t("serverDetail.danger.deleteButton"),
          }),
        );
        const dialog = screen.getByRole("dialog", {
          name: t("serverDetail.delete.dialogTitle"),
        });
        const loss = {
          en: /deleting the server loses the changes since the last snapshot/,
          ja: /削除すると前回のスナップショット以降の変更は失われます/,
        }[language];
        expect(loss.test(dialog.textContent ?? "")).toBe(warns);
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );

  // The cache can still show the server released when the API finds it
  // assigned; the refusal toasts the one neutral release message every surface
  // shows.
  it("toasts the release reason when the delete answers 409 server_assigned", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
    });
    mockApi.delete.mockRejectedValue(
      new ApiError(409, { reason: "server_assigned" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.danger.deleteButton"),
      }),
    );
    fireEvent.change(screen.getByPlaceholderText("survival"), {
      target: { value: "survival" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.delete.confirm") }),
    );

    expect(
      (await screen.findByText(t("common.serverAssigned"))).closest(".toast"),
    ).not.toBeNull();
    expect(navigateMock).not.toHaveBeenCalledWith(`/communities/${CID}`);
  });

  // The delete packs the world first, and refuses while the store cannot
  // read a file of it: an outage, or one damaged file that no retry clears.
  it("toasts its own text, which names a backup restore, when the delete answers 503 storage_unavailable", async () => {
    routeGet({
      srv: {
        observed_state: "stopped",
        desired_state: "stopped",
        assigned_worker_id: null,
      },
    });
    mockApi.delete.mockRejectedValue(
      new ApiError(503, { reason: "storage_unavailable" }),
    );
    renderPage();

    await screen.findByText("survival");
    openSettings();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.danger.deleteButton"),
      }),
    );
    fireEvent.change(screen.getByPlaceholderText("survival"), {
      target: { value: "survival" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.delete.confirm") }),
    );

    const text = t("serverDetail.deleteStorageUnavailable");
    expect((await screen.findByText(text)).closest(".toast")).not.toBeNull();
    expect(en["serverDetail.deleteStorageUnavailable"]).toMatch(
      /restore a backup/,
    );
    expect(ja["serverDetail.deleteStorageUnavailable"]).toMatch(
      /バックアップを復元/,
    );
  });

  describe("the release frame (#3852)", () => {
    let restoreWs: () => void;
    beforeEach(() => {
      restoreWs = installMockWebSocket();
    });
    afterEach(() => restoreWs());

    it("enables Delete once the Worker is released", async () => {
      routeGet({
        srv: {
          observed_state: "stopped",
          desired_state: "stopped",
          assigned_worker_id: "worker-a",
        },
      });
      renderPage();

      await screen.findByText("survival");
      openSettings();
      const remove = screen.getByRole("button", {
        name: t("serverDetail.danger.deleteButton"),
      });
      expect(remove).toBeDisabled();

      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          serverFrame("status", { assigned_worker_id: null }),
        );
      });

      // The frame alone frees it: every REST read still answers worker-a.
      await waitFor(() => expect(remove).toBeEnabled());
      expect(
        screen.queryByText(t("serverDetail.danger.deleteAwaitsRelease")),
      ).not.toBeInTheDocument();
    });
  });
});

function serverFrame(stream: string, payload: unknown) {
  return JSON.stringify({ stream, ts: "t", payload });
}

// Resolves on the next animation frame, after the callbacks requested before it.
function nextFrame(): Promise<void> {
  return new Promise((resolve) => requestAnimationFrame(() => resolve()));
}

describe("ServerDetailPage Overview live streams", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  it("renders metrics from the stream and the log tail", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("metrics", {
          cpu_millis: 1500,
          memory_bytes: 2 * 1024 * 1024,
          player_count: 4,
        }),
      );
      MockWebSocket.last().message(
        serverFrame("log", { line: "starting up", stream: "stdout" }),
      );
    });
    await act(nextFrame);

    // CPU 1500 milli-cores → 1.5 cores; players 4; memory 2 MiB.
    expect(screen.getByText("1.5")).toBeInTheDocument();
    expect(screen.getByText("4")).toBeInTheDocument();
    expect(screen.getByText("starting up")).toBeInTheDocument();
  });

  it("shows a collecting state until the first metrics frame", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
    });
    expect(
      screen.getByText(t("serverDetail.metric.collecting")),
    ).toBeInTheDocument();

    act(() => {
      MockWebSocket.last().message(
        serverFrame("metrics", {
          cpu_millis: 1500,
          memory_bytes: 2 * 1024 * 1024,
          player_count: 4,
        }),
      );
    });
    expect(screen.getByText("1.5")).toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.metric.collecting")),
    ).not.toBeInTheDocument();
  });

  it("shows the collecting state while the server is starting", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "starting" }));
    renderPage();
    await screen.findByText("survival");

    // Coming up but no frame yet: "collecting", not the stopped copy.
    expect(
      screen.getByText(t("serverDetail.metric.collecting")),
    ).toBeInTheDocument();
  });

  it("says metrics are unavailable while the server is stopped", async () => {
    mockApi.get.mockResolvedValue(
      server({ observed_state: "stopped", desired_state: "stopped" }),
    );
    renderPage();
    await screen.findByText("survival");

    expect(screen.getByText(t("serverDetail.metric.idle"))).toBeInTheDocument();
  });

  it("drops stale metrics and shows idle when the server stops mid-view", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("metrics", {
          cpu_millis: 1500,
          memory_bytes: 2 * 1024 * 1024,
          player_count: 4,
        }),
      );
    });
    expect(screen.getByText("1.5")).toBeInTheDocument();

    // The server stops: the strip falls back to idle, not the last value.
    act(() => {
      MockWebSocket.last().message(
        serverFrame("status", { state: "stopped", detail: "" }),
      );
    });
    expect(screen.queryByText("1.5")).not.toBeInTheDocument();
    expect(screen.getByText(t("serverDetail.metric.idle"))).toBeInTheDocument();
  });

  // The online players card: drawn from the latest metrics frame.
  function playersFrame(extra: Record<string, unknown>) {
    return serverFrame("metrics", {
      cpu_millis: 1500,
      memory_bytes: 2 * 1024 * 1024,
      ...extra,
    });
  }

  function onlineNames(): string[] {
    const list = screen.getByRole("list", {
      name: t("serverDetail.online.heading"),
    });
    return within(list)
      .getAllByRole("listitem")
      .map((item) => {
        // Each name sits alone in its own <bdi>, so a bidi control in one
        // name cannot reorder the names around it.
        expect(item.querySelector("bdi")?.textContent).toBe(item.textContent);
        return item.textContent ?? "";
      });
  }

  it("lists the names of the players in the latest frame", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        playersFrame({ player_count: 1, player_names: ["Steve"] }),
      );
      MockWebSocket.last().message(
        playersFrame({
          player_count: 3,
          player_names: ["§a[Admin] Alex", "‮evil", "Bob"],
        }),
      );
    });

    // The server's order, with the formatting codes removed.
    expect(onlineNames()).toEqual(["[Admin] Alex", "‮evil", "Bob"]);
    expect(screen.queryByText("Steve")).not.toBeInTheDocument();
  });

  it("says nobody is online when the frame lists no names", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        playersFrame({ player_count: 0, player_names: [] }),
      );
    });

    expect(screen.getByText(t("serverDetail.online.none"))).toBeInTheDocument();
  });

  it("counts the players the list leaves out", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    // The Worker sends at most 100 names; the count stays the total.
    const names = Array.from({ length: 100 }, (_, i) => `player${i}`);
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        playersFrame({ player_count: 103, player_names: names }),
      );
    });

    expect(onlineNames()).toEqual(names);
    expect(
      screen.getByText(t("serverDetail.online.more", { count: 3 })),
    ).toBeInTheDocument();
  });

  it.each([
    ["missing", {}],
    ["null", { player_names: null }],
  ])("shows the count alone when player_names is %s", async (_, extra) => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(playersFrame({ player_count: 4, ...extra }));
    });

    expect(
      screen.getByText(t("serverDetail.online.namesUnknown", { count: 4 })),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("list", { name: t("serverDetail.online.heading") }),
    ).not.toBeInTheDocument();
  });

  it("drops the online players card when the server goes to rest", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        playersFrame({ player_count: 1, player_names: ["Alex"] }),
      );
    });
    expect(onlineNames()).toEqual(["Alex"]);

    act(() => {
      MockWebSocket.last().message(
        serverFrame("status", { state: "stopped", detail: "" }),
      );
    });
    expect(
      screen.queryByText(t("serverDetail.online.heading")),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Alex")).not.toBeInTheDocument();
  });

  it("drops the live players when the socket is down and a read finds the server at rest (#5079)", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        playersFrame({ player_count: 1, player_names: ["Alex"] }),
      );
    });
    expect(onlineNames()).toEqual(["Alex"]);

    // The socket drops, and its REST fallback reads the server stopped.
    mockApi.get.mockResolvedValue(
      server({ observed_state: "stopped", desired_state: "stopped" }),
    );
    act(() => {
      MockWebSocket.last().fail();
    });

    // The strip holds no sample, so no player count, and no card.
    expect(
      await screen.findByText(t("serverDetail.metric.idle")),
    ).toBeInTheDocument();
    expect(screen.getByText(t("dashboard.state.stopped"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.online.heading")),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Alex")).not.toBeInTheDocument();
  });

  it("switches to the Console tab via the tail link", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.openConsole") }),
    );
    expect(
      screen.getByRole("checkbox", { name: t("serverDetail.console.follow") }),
    ).toBeInTheDocument();
  });

  it("shows the degraded indicator when the socket drops", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().fail();
    });
    expect(screen.getByText(t("dashboard.liveDegraded"))).toBeInTheDocument();
  });

  it("shows the crash detail when a crashed status frame carries a detail string", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", {
          state: "crashed",
          detail: "container exited unexpectedly",
        }),
      );
    });

    expect(screen.getByText(t("serverDetail.crashDetail"))).toBeInTheDocument();
    expect(
      screen.getByText("container exited unexpectedly"),
    ).toBeInTheDocument();
  });

  it("hides the crash detail when the server recovers from crashed to running", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "stopped" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", {
          state: "crashed",
          detail: "forge install produced no args file",
        }),
      );
    });
    expect(
      screen.getByText("forge install produced no args file"),
    ).toBeInTheDocument();

    act(() => {
      MockWebSocket.last().message(
        serverFrame("status", { state: "running", detail: "" }),
      );
    });
    expect(
      screen.queryByText("forge install produced no args file"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.crashDetail")),
    ).not.toBeInTheDocument();
  });

  it("does not show crash detail for a running server even if detail is non-empty", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", {
          state: "running",
          detail: "some info",
        }),
      );
    });
    expect(screen.queryByText("some info")).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.crashDetail")),
    ).not.toBeInTheDocument();
  });

  it("shows crash guidance banner with View Console link when server is crashed", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", { state: "crashed", detail: "" }),
      );
    });

    expect(
      screen.getByText(t("serverDetail.crashBanner.autoRestart")),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: t("serverDetail.crashBanner.viewConsole"),
      }),
    ).toBeInTheDocument();
  });

  it("switches to the Console tab when the crash banner View Console link is clicked", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", { state: "crashed", detail: "" }),
      );
    });

    fireEvent.click(
      screen.getByRole("button", {
        name: t("serverDetail.crashBanner.viewConsole"),
      }),
    );

    expect(
      screen.getByRole("checkbox", { name: t("serverDetail.console.follow") }),
    ).toBeInTheDocument();
  });

  // Install crash diagnostics: the crash reason a status frame carries selects
  // a specific message and gates the install-log affordance.
  async function crashWithReason(reason: string | undefined) {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", { state: "crashed", detail: "boom", reason }),
      );
    });
  }

  it.each([
    [
      "forge_install_out_of_memory",
      "serverDetail.crashReason.forgeInstallOutOfMemory",
    ],
    [
      "forge_install_java_incompatible",
      "serverDetail.crashReason.forgeInstallJavaIncompatible.lead",
    ],
    // Crashes of the server process itself.
    ["java_incompatible", "serverDetail.crashReason.javaIncompatible.lead"],
    ["out_of_memory", "serverDetail.crashReason.outOfMemory"],
  ] as const)("explains a %s crash", async (reason, key) => {
    await crashWithReason(reason);

    // The fixture is a paper server: any type but neoforge reads Forge.
    expect(screen.getByText(t(key, { loader: "Forge" }))).toBeInTheDocument();
    // The Worker's own detail stays visible beside the explanation.
    expect(screen.getByText("boom")).toBeInTheDocument();
  });

  it.each([
    "forge_install_failed",
    "forge_install_out_of_memory",
    "forge_install_java_incompatible",
  ])("offers the install log for a %s crash", async (reason) => {
    await crashWithReason(reason);

    expect(
      screen.getByRole("button", { name: t("serverDetail.installLog.view") }),
    ).toBeInTheDocument();
  });

  it.each([
    undefined,
    "",
    "a_reason_this_client_does_not_know",
    // Not an install crash, and restarted like an unclassified one.
    "java_incompatible",
    "out_of_memory",
  ])(
    "does not offer the install log for a crash with reason %s",
    async (reason) => {
      await crashWithReason(reason);

      expect(
        screen.getByText(t("serverDetail.crashBanner.autoRestart")),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: t("serverDetail.installLog.view"),
        }),
      ).not.toBeInTheDocument();
    },
  );

  // The crash's reason and detail are stored with the server's state, so a page
  // loaded after the crash explains it as an open page did.
  it("explains a crash read after a reload, with no live frame", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "crashed",
        crash_reason: "forge_install_out_of_memory",
        crash_detail: "installer ran out of memory",
      }),
    );
    renderPage();
    await screen.findByText("survival");

    expect(screen.getByText("installer ran out of memory")).toBeInTheDocument();
    expect(
      screen.getByText(
        t("serverDetail.crashReason.forgeInstallOutOfMemory", {
          loader: "Forge",
        }),
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("serverDetail.installLog.view") }),
    ).toBeInTheDocument();
  });

  // A NeoForge install runs the same supervised phase under the forge_install_*
  // reasons, so the explanation and the install log name the server's loader.
  it("names NeoForge in the explanation and the install log of a neoforge server", async () => {
    mockApi.get.mockImplementation((path: string) =>
      Promise.resolve(
        path.includes("/files?")
          ? {
              path: "logs/forge-install.log",
              content_base64: btoa("installer output"),
            }
          : server({
              server_type: "neoforge",
              observed_state: "crashed",
              crash_reason: "forge_install_java_incompatible",
              crash_detail: "neoforge install failed",
            }),
      ),
    );
    renderPage();
    await screen.findByText("survival");

    const explanation = screen.getByText(
      t("serverDetail.crashReason.forgeInstallJavaIncompatible.lead", {
        loader: "NeoForge",
      }),
    );
    expect(explanation).toHaveTextContent("The NeoForge installer");
    expect(explanation.textContent).not.toMatch(/(?<!Neo)Forge|\{loader\}/);

    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.installLog.view") }),
    );
    expect(
      await screen.findByRole("log", { name: "NeoForge install log" }),
    ).toHaveTextContent("installer output");
  });

  // The language switch remounts the page under the query cache, which drops
  // what only the page's own state held.
  it("keeps a live crash's explanation across a language switch", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", {
          state: "crashed",
          detail: "java.lang.UnsupportedClassVersionError",
          reason: "forge_install_java_incompatible",
        }),
      );
    });
    // The row as the API now stores it, for the remounted page's read.
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "crashed",
        crash_reason: "forge_install_java_incompatible",
        crash_detail: "java.lang.UnsupportedClassVersionError",
      }),
    );

    try {
      act(() => {
        setLanguage("ja");
      });

      expect(
        screen.getByText(
          t("serverDetail.crashReason.forgeInstallJavaIncompatible.lead", {
            loader: "Forge",
          }),
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText("java.lang.UnsupportedClassVersionError"),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: t("serverDetail.installLog.view") }),
      ).toBeInTheDocument();
    } finally {
      act(() => {
        setLanguage("en");
      });
    }
  });

  // The reconciler does not restart these crashes, since the next install fails
  // the same way.
  it.each(["forge_install_out_of_memory", "forge_install_java_incompatible"])(
    "tells the operator a %s crash under a running intent is not restarted automatically",
    async (reason) => {
      mockApi.get.mockResolvedValue(
        server({
          observed_state: "crashed",
          crash_reason: reason,
          crash_not_restarted: true,
        }),
      );
      renderPage();
      await screen.findByText("survival");

      expect(
        screen.getByText(t("serverDetail.crashBanner.noAutoRestart")),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(t("serverDetail.crashBanner.autoRestart")),
      ).not.toBeInTheDocument();
      // Nothing converges it until the operator acts, so no "applying" hint.
      expect(
        screen.queryByText(t("serverDetail.converging")),
      ).not.toBeInTheDocument();
    },
  );

  // Right after the operator's start the row still reads crashed with the old
  // reason, and the reconciler replays that start if its answer was lost: the
  // API reports the crash as restarted.
  it.each([
    [null, false],
    ["forge_install_failed", false],
    ["forge_install_out_of_memory", false],
  ])(
    "keeps the automatic restart line for a crash with reason %s and the flag %s",
    async (reason, notRestarted) => {
      mockApi.get.mockResolvedValue(
        server({
          observed_state: "crashed",
          crash_reason: reason,
          crash_not_restarted: notRestarted,
        }),
      );
      renderPage();
      await screen.findByText("survival");

      expect(
        screen.getByText(t("serverDetail.crashBanner.autoRestart")),
      ).toBeInTheDocument();
      expect(
        screen.getByText(t("serverDetail.converging")),
      ).toBeInTheDocument();
    },
  );

  it("follows a live crash the reconciler leaves alone until a start comes after it", async () => {
    mockApi.get.mockResolvedValue(server({ observed_state: "running" }));
    renderPage();
    await screen.findByText("survival");
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", {
          state: "crashed",
          detail: "installer ran out of memory",
          reason: "forge_install_out_of_memory",
        }),
      );
    });
    expect(
      screen.getByText(t("serverDetail.crashBanner.noAutoRestart")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.converging")),
    ).not.toBeInTheDocument();

    // The operator stops it, raises the limit and starts it: the row reads
    // crashed until the Worker reports the new launch, which the reconciler
    // replays if needed.
    act(() => {
      MockWebSocket.last().message(
        serverFrame("status", { desired_state: "stopped" }),
      );
      MockWebSocket.last().message(
        serverFrame("status", { desired_state: "running" }),
      );
    });
    expect(
      await screen.findByText(t("serverDetail.crashBanner.autoRestart")),
    ).toBeInTheDocument();
    expect(screen.getByText(t("serverDetail.converging"))).toBeInTheDocument();
  });

  it("does not offer the install log without file:read", async () => {
    mockCan = (code) => code !== "file:read";
    await crashWithReason("forge_install_failed");

    expect(
      screen.queryByRole("button", { name: t("serverDetail.installLog.view") }),
    ).not.toBeInTheDocument();
  });

  it("labels the Start button as Restart when the server is crashed", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "crashed",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    );
    renderPage();
    await screen.findByText("survival");

    expect(
      screen.getByRole("button", {
        name: t("serverDetail.startCrashed"),
      }),
    ).toBeInTheDocument();
  });

  // A crash under a running intent: the API refuses a start under that intent,
  // a restart finds no live instance on the Worker, and the reconciler restarts
  // the server on its own. So the banner says so and only Stop is offered.
  it("tells the operator a crash under a running intent restarts automatically and offers only Stop", async () => {
    mockApi.get.mockResolvedValue(
      server({ observed_state: "crashed", desired_state: "running" }),
    );
    renderPage();
    await screen.findByText("survival");

    expect(
      screen.getByText(t("serverDetail.crashBanner.autoRestart")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.crashBanner.guidance")),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Stop/ })).toBeInTheDocument();
    // serverDetail.restart and serverDetail.startCrashed share one label, so
    // this asserts neither a Restart nor a relabelled Start is offered.
    expect(
      screen.queryByRole("button", { name: t("serverDetail.restart") }),
    ).not.toBeInTheDocument();
  });

  // The server is started from another tab, then crashes; the stream carries
  // the new intent, so the page offers the running/crashed controls without a
  // reload.
  it("follows an intent changed elsewhere when the server then crashes", async () => {
    mockApi.get.mockResolvedValue(
      server({ observed_state: "stopped", desired_state: "stopped" }),
    );
    renderPage();
    await screen.findByText("survival");

    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().message(
        serverFrame("status", { desired_state: "running" }),
      );
      MockWebSocket.last().message(
        serverFrame("status", { state: "crashed", detail: "" }),
      );
    });

    expect(
      screen.getByText(t("serverDetail.crashBanner.autoRestart")),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Stop/ })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("serverDetail.restart") }),
    ).not.toBeInTheDocument();
  });

  // A crash after an operator stop: Start (labelled Restart) is accepted, so the
  // banner keeps sending the operator to it.
  it("keeps the Restart guidance for a crash under a stopped intent", async () => {
    mockApi.get.mockResolvedValue(
      server({
        observed_state: "crashed",
        desired_state: "stopped",
        assigned_worker_id: null,
      }),
    );
    renderPage();
    await screen.findByText("survival");

    expect(
      screen.getByText(t("serverDetail.crashBanner.guidance")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.crashBanner.autoRestart")),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("serverDetail.startCrashed") }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Stop/ }),
    ).not.toBeInTheDocument();
  });
});

describe("ServerDetailPage Console tab", () => {
  let restoreWs: () => void;

  beforeEach(() => {
    restoreWs = installMockWebSocket();
  });
  afterEach(() => {
    restoreWs();
  });

  async function openConsole(overrides: Record<string, unknown> = {}) {
    mockApi.get.mockResolvedValue(server(overrides));
    renderPage();
    await screen.findByText("survival");
    fireEvent.click(
      screen.getByRole("tab", { name: t("serverDetail.tab.console") }),
    );
  }

  it("shows the empty-state placeholder when the stream has no output", async () => {
    await openConsole({ observed_state: "running" });
    expect(
      screen.getByText(t("serverDetail.logTailEmpty")),
    ).toBeInTheDocument();
  });

  it("hides the empty-state placeholder once the stream has output", async () => {
    await openConsole({ observed_state: "running" });
    act(() => {
      MockWebSocket.last().message(
        serverFrame("log", { line: "hello world", stream: "stdout" }),
      );
    });
    await act(nextFrame);
    expect(screen.getByText("hello world")).toBeInTheDocument();
    expect(
      screen.queryByText(t("serverDetail.logTailEmpty")),
    ).not.toBeInTheDocument();
  });

  it("renders a burst of log frames once, with every line in order", async () => {
    await openConsole({ observed_state: "running" });
    const lines = Array.from({ length: 1000 }, (_, i) => `line ${i}`);
    pageCommits = 0;
    // The socket delivers each frame as an event of its own.
    for (const line of lines) {
      act(() => {
        MockWebSocket.last().message(
          serverFrame("log", { line, stream: "stdout" }),
        );
      });
    }
    await act(nextFrame);
    expect(pageCommits).toBe(1);
    expect(
      Array.from(
        document.querySelectorAll(".log-line"),
        (row) => row.textContent,
      ),
    ).toEqual(lines);
  });

  it("color-keys each server line by its stream", async () => {
    await openConsole({ observed_state: "running" });
    act(() => {
      MockWebSocket.last().message(
        serverFrame("log", { line: "out line", stream: "stdout" }),
      );
      MockWebSocket.last().message(
        serverFrame("log", { line: "err line", stream: "stderr" }),
      );
    });
    await act(nextFrame);
    expect(screen.getByText("out line")).toHaveClass("log-line", "stdout");
    expect(screen.getByText("err line")).toHaveClass("log-line", "stderr");
  });

  it("renders the gap marker as a missed-events divider", async () => {
    await openConsole({ observed_state: "running" });
    act(() => {
      MockWebSocket.last().message(serverFrame("gap", {}));
    });
    await act(nextFrame);
    expect(
      screen.getByText(t("serverDetail.missedEvents")),
    ).toBeInTheDocument();
  });

  it("filters the stream by the text filter", async () => {
    await openConsole({ observed_state: "running" });
    act(() => {
      MockWebSocket.last().message(
        serverFrame("log", { line: "keep me", stream: "stdout" }),
      );
      MockWebSocket.last().message(
        serverFrame("log", { line: "drop this", stream: "stdout" }),
      );
    });
    await act(nextFrame);
    fireEvent.change(
      screen.getByPlaceholderText(t("serverDetail.console.filter")),
      { target: { value: "keep" } },
    );
    expect(screen.getByText("keep me")).toBeInTheDocument();
    expect(screen.queryByText("drop this")).not.toBeInTheDocument();
  });

  it("filters against §-stripped text, matching what is displayed", async () => {
    await openConsole({ observed_state: "running" });
    act(() => {
      MockWebSocket.last().message(
        serverFrame("log", {
          line: " §8- §afloodgate§r, §aGeyser-Spigot",
          stream: "stdout",
        }),
      );
      MockWebSocket.last().message(
        serverFrame("log", { line: "unrelated line", stream: "stdout" }),
      );
    });
    await act(nextFrame);
    fireEvent.change(
      screen.getByPlaceholderText(t("serverDetail.console.filter")),
      { target: { value: "floodgate, geyser" } },
    );
    expect(screen.getByText(/floodgate, Geyser-Spigot/)).toBeInTheDocument();
    expect(screen.queryByText("unrelated line")).not.toBeInTheDocument();
  });

  it("clears the stream", async () => {
    await openConsole({ observed_state: "running" });
    act(() => {
      MockWebSocket.last().message(
        serverFrame("log", { line: "before clear", stream: "stdout" }),
      );
    });
    await act(nextFrame);
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.console.clear") }),
    );
    expect(screen.queryByText("before clear")).not.toBeInTheDocument();
  });

  it("disables the RCON input with a hint when not running", async () => {
    await openConsole({ observed_state: "stopped" });
    expect(
      screen.getByPlaceholderText(t("serverDetail.console.notRunning")),
    ).toBeDisabled();
    expect(
      screen.getAllByText(t("serverDetail.console.notRunning")).length,
    ).toBeGreaterThan(0);
  });

  it("hides the RCON input without server:command", async () => {
    mockCan = (code) => code !== "server:command";
    await openConsole({ observed_state: "running" });
    expect(
      screen.queryByRole("button", { name: t("serverDetail.console.send") }),
    ).not.toBeInTheDocument();
  });

  it("sends a command and echoes the command + output distinctly", async () => {
    mockApi.post.mockResolvedValue({ output: "There are 0 players" });
    await openConsole({ observed_state: "running" });

    const input = screen.getByPlaceholderText(
      t("serverDetail.console.commandPlaceholder"),
    );
    fireEvent.change(input, { target: { value: "list" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.console.send") }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/command`,
        { body: JSON.stringify({ line: "list" }) },
      ),
    );
    expect(await screen.findByText("There are 0 players")).toBeInTheDocument();
    expect(screen.getByText(/list/)).toBeInTheDocument();
  });

  it("sends a command of exactly the length limit", async () => {
    mockApi.post.mockResolvedValue({ output: "ok" });
    await openConsole({ observed_state: "running" });

    // Three bytes per character: the limit is in UTF-8 bytes.
    const line = "あ".repeat(MAX_CONSOLE_LINE_BYTES / 3);
    fireEvent.change(
      screen.getByPlaceholderText(t("serverDetail.console.commandPlaceholder")),
      { target: { value: line } },
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.console.send") }),
    );

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/command`,
        { body: JSON.stringify({ line }) },
      ),
    );
  });

  it("keeps the focus in the input while a command runs, and sends the next one after it (#5654)", async () => {
    let answer = (_answer: { output: string }) => {};
    mockApi.post.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    mockApi.post.mockResolvedValue({ output: "ok" });
    await openConsole({ observed_state: "running" });
    const input = screen.getByPlaceholderText(
      t("serverDetail.console.commandPlaceholder"),
    );
    const enter = (line: string) => {
      fireEvent.change(input, { target: { value: line } });
      fireEvent.keyDown(input, { key: "Enter" });
    };
    input.focus();
    enter("list");
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(1));
    expect(input).toBeEnabled();
    expect(input).toHaveFocus();

    enter("say hi");
    expect(input).toHaveValue("say hi");
    expect(mockApi.post).toHaveBeenCalledTimes(1);

    await act(async () => answer({ output: "" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("serverDetail.console.send") }),
      ).toBeEnabled(),
    );
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(mockApi.post).toHaveBeenCalledTimes(2));
  });

  it("refuses a command past the length limit before sending it", async () => {
    await openConsole({ observed_state: "running" });

    // 483 characters, under the limit as characters, but 1,449 bytes.
    const line = "あ".repeat(MAX_CONSOLE_LINE_BYTES / 3 + 1);
    const input = screen.getByPlaceholderText(
      t("serverDetail.console.commandPlaceholder"),
    );
    fireEvent.change(input, { target: { value: line } });

    expect(input).toBeInvalid();
    expect(screen.getByRole("alert")).toHaveTextContent(
      t("serverDetail.console.tooLong", {
        max: MAX_CONSOLE_LINE_BYTES,
        size: MAX_CONSOLE_LINE_BYTES + 3,
      }),
    );
    expect(
      screen.getByRole("button", { name: t("serverDetail.console.send") }),
    ).toBeDisabled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mockApi.post).not.toHaveBeenCalled();
    // The line is kept so it can be shortened.
    expect(input).toHaveValue(line);
  });

  it("names the cause of a failed command in the transcript and in one alert", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(503, { reason: "worker_unavailable" }),
    );
    await openConsole({ observed_state: "running" });

    const input = screen.getByPlaceholderText(
      t("serverDetail.console.commandPlaceholder"),
    );
    fireEvent.change(input, { target: { value: "stop" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverDetail.console.send") }),
    );

    const message = t("serverDetail.console.error.workerUnavailable");
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(message);
  });

  it("recalls the last command with ArrowUp", async () => {
    mockApi.post.mockResolvedValue({ output: "ok" });
    await openConsole({ observed_state: "running" });

    const input = screen.getByPlaceholderText(
      t("serverDetail.console.commandPlaceholder"),
    ) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "say hi" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());

    fireEvent.keyDown(input, { key: "ArrowUp" });
    expect(input.value).toBe("say hi");
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(input.value).toBe("");
  });

  // Enter that confirms an IME conversion, and ↑/↓ that pick a candidate, are
  // the IME's: no half-typed command is sent, and the line stays.
  describe("keys the IME is composing with", () => {
    async function sendSayHi() {
      mockApi.post.mockResolvedValue({ output: "ok" });
      await openConsole({ observed_state: "running" });
      const input = screen.getByPlaceholderText(
        t("serverDetail.console.commandPlaceholder"),
      ) as HTMLInputElement;
      fireEvent.change(input, { target: { value: "say hi" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await screen.findByText("ok");
      mockApi.post.mockClear();
      return input;
    }

    it.each([{ isComposing: true }, { keyCode: 229 }])(
      "leaves Enter to the IME, not sending the line (%o)",
      async (composing) => {
        await openConsole({ observed_state: "running" });
        const input = screen.getByPlaceholderText(
          t("serverDetail.console.commandPlaceholder"),
        ) as HTMLInputElement;
        fireEvent.change(input, { target: { value: "say こんにちは" } });

        const notPrevented = fireEvent.keyDown(input, {
          key: "Enter",
          ...composing,
        });
        // A send would have reached the API by now.
        await act(async () => {});

        expect(mockApi.post).not.toHaveBeenCalled();
        expect(input.value).toBe("say こんにちは");
        expect(notPrevented).toBe(true);
      },
    );

    it.each([{ isComposing: true }, { keyCode: 229 }])(
      "leaves ArrowUp to the IME, not recalling history (%o)",
      async (composing) => {
        const input = await sendSayHi();
        fireEvent.change(input, { target: { value: "say こんにちは" } });

        const notPrevented = fireEvent.keyDown(input, {
          key: "ArrowUp",
          ...composing,
        });

        expect(input.value).toBe("say こんにちは");
        expect(notPrevented).toBe(true);
      },
    );

    it.each([{ isComposing: true }, { keyCode: 229 }])(
      "leaves ArrowDown to the IME, not stepping through history (%o)",
      async (composing) => {
        const input = await sendSayHi();
        fireEvent.keyDown(input, { key: "ArrowUp" });
        fireEvent.change(input, { target: { value: "say hiこんにちは" } });

        const notPrevented = fireEvent.keyDown(input, {
          key: "ArrowDown",
          ...composing,
        });

        expect(input.value).toBe("say hiこんにちは");
        expect(notPrevented).toBe(true);
      },
    );
  });
});

// The Back button, against the in-memory router.
function BackProbe() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      router-back
    </button>
  );
}

describe("ServerDetailPage a direct jump to another server (#4302)", () => {
  // s2 came before s1 in this tab's history with the same file open, and its
  // page and file are still cached, so Back shows it straight away.
  const S2 = "s2";
  const atRest = {
    desired_state: "stopped",
    observed_state: "stopped",
    assigned_worker_id: null,
  };
  const entry = (sid: string) =>
    `/communities/${CID}/servers/${sid}?file=a.txt#files`;
  const contentKey = (sid: string) => ["files", "content", CID, sid, "a.txt"];
  const s2File = { path: "a.txt", content_base64: btoa("S2-text") };

  let restoreWs: () => void;
  let answerS2: () => void;
  beforeEach(() => {
    restoreWs = installMockWebSocket();
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("&list=true")) {
        return Promise.resolve({
          path: "",
          truncated: false,
          entries: [{ name: "a.txt", kind: "file", size: 0 }],
        });
      }
      if (path.includes(`/servers/${SID}/files?`)) {
        return Promise.resolve({
          path: "a.txt",
          content_base64: btoa("S1-old"),
        });
      }
      // s2's file is read again on the jump: held, so only its cache shows.
      if (path.includes(`/servers/${S2}/files?`)) {
        return new Promise((resolve) => {
          answerS2 = () => resolve(s2File);
        });
      }
      return Promise.resolve(
        path.endsWith(`/servers/${S2}`)
          ? server({ ...atRest, id: S2, name: "creative" })
          : server(atRest),
      );
    });
  });
  afterEach(() => restoreWs());

  function renderJump() {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    queryClient.setQueryData(
      serverKey(CID, S2),
      server({ ...atRest, id: S2, name: "creative" }),
    );
    queryClient.setQueryData(contentKey(S2), s2File);
    render(
      <MemoryDataRouter
        initialEntries={[entry(S2), entry(SID)]}
        initialIndex={1}
      >
        <QueryClientProvider client={queryClient}>
          <ToastProvider>
            <Routes>
              <Route
                path="/communities/:cid/servers/:sid"
                element={<ServerDetailPage />}
              />
            </Routes>
            <BackProbe />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryDataRouter>,
    );
    return queryClient;
  }

  const editor = () =>
    screen.getByLabelText(t("files.editorLabel")) as HTMLTextAreaElement;
  const saveButton = () =>
    screen.getByRole("button", { name: t("files.save") });

  async function typeOnS1(text: string) {
    await screen.findByDisplayValue("S1-old");
    fireEvent.change(editor(), { target: { value: text } });
  }

  async function jumpToS2() {
    fireEvent.click(screen.getByRole("button", { name: "router-back" }));
    // s1's draft is held, so the jump asks first.
    fireEvent.click(
      await screen.findByRole("button", { name: t("files.unsaved.discard") }),
    );
    await screen.findByRole("heading", { level: 1, name: "creative" });
  }

  it("shows s2's file after a jump from s1's draft, and saves s2's text to s2", async () => {
    mockApi.put.mockResolvedValue(undefined);
    renderJump();
    await typeOnS1("S1-draft");

    await jumpToS2();

    expect(editor().value).toBe("S2-text");
    fireEvent.change(editor(), { target: { value: "S2-edit" } });
    // Save waits for the read of the file.
    act(() => answerS2());
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    const [path, init] = mockApi.put.mock.calls[0] as [
      string,
      { body: string },
    ];
    expect(path).toContain(`/servers/${S2}/files?path=a.txt`);
    expect(JSON.parse(init.body)).toEqual({ content_base64: btoa("S2-edit") });
  });

  it("leaves s2's cached file alone when s1's save answers after the jump", async () => {
    let answer: () => void = () => {};
    mockApi.put.mockReturnValue(
      new Promise<void>((resolve) => {
        answer = resolve;
      }),
    );
    const queryClient = renderJump();
    await typeOnS1("S1-saved");
    fireEvent.click(saveButton());
    await waitFor(() => expect(mockApi.put).toHaveBeenCalled());

    await jumpToS2();
    await act(async () => answer());
    await screen.findByText(t("files.saved"));

    expect(queryClient.getQueryData(contentKey(S2))).toEqual(s2File);
  });
});

describe("sparklinePoints", () => {
  it("scales a series to the viewbox, inverting y so high reads high", () => {
    // min=0 max=10 over width 100 / height 20, three samples → x at 0,50,100.
    // y inverts: value 0 → bottom (20), value 10 → top (0), value 5 → mid (10).
    expect(sparklinePoints([0, 10, 5], 100, 20)).toBe(
      "0.0,20.0 50.0,0.0 100.0,10.0",
    );
  });

  it("flattens a constant series to the baseline without dividing by zero", () => {
    expect(sparklinePoints([4, 4, 4], 100, 20)).toBe(
      "0.0,20.0 50.0,20.0 100.0,20.0",
    );
  });
});
