/**
 * Tests for the plugins tab, with a mocked API. The first ones cover the
 * dependency/compatibility validation checklist: it shows each finding kind, or
 * the all-clear message when there is none.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { DownloadTooLargeError } from "../api/download.ts";
import type { components } from "../api/schema";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { _resetForTesting as resetUploadProgress } from "../components/useUploadProgress.ts";
import { humanizeBytes } from "../format.ts";
import { setLanguage, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { meta } from "../test/meta.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { ServerDetailPage } from "./ServerDetailPage.tsx";
import { ServerPluginsTab } from "./ServerPluginsTab.tsx";

type PluginValidationResponse =
  components["schemas"]["PluginValidationResponse"];

const CID = "c1";
const SID = "s1";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

const mockPostFormWithProgress = vi.hoisted(() => vi.fn());

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return {
    ...actual,
    api: mockApi,
    postFormWithProgress: mockPostFormWithProgress,
  };
});

// Only `downloadFile` is stubbed; the rest of the module stays real so the
// error class it exports (`DownloadTooLargeError`) survives the mock.
const mockDownload = vi.hoisted(() => ({ downloadFile: vi.fn() }));

vi.mock("../api/download.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/download.ts")>(
      "../api/download.ts",
    );
  return { ...actual, ...mockDownload };
});

vi.mock("../permissions/ActiveCommunityProvider.tsx", () => ({
  useActiveCommunity: () => ({
    communityId: CID,
    setCommunityId: vi.fn(),
    communities: [{ id: CID, name: "Sakura" }],
  }),
}));
// The detail page reads its capabilities here; the tab alone takes `can`.
vi.mock("../permissions/useCan.ts", () => ({
  usePermissions: () => ({ status: "loaded", can: allow }),
}));

// biome-ignore lint/suspicious/noExplicitAny: minimal server fixture for the tab.
function server(overrides: Record<string, unknown> = {}): any {
  return {
    id: SID,
    community_id: CID,
    name: "srv",
    server_type: "fabric",
    mc_edition: "java",
    mc_version: "1.21",
    desired_state: "stopped",
    observed_state: "stopped",
    assigned_worker_id: null,
    ...overrides,
  };
}

const allow: Can = () => true;

const EMPTY_VALIDATION: PluginValidationResponse = {
  missing_deps: [],
  missing_catalog_deps: [],
  version_unsatisfied: [],
  conflicts: [],
  mc_mismatch: [],
};

function plugin(overrides: Record<string, unknown> = {}) {
  return {
    id: "p1",
    server_id: SID,
    rel_path: "mods/sodium.jar",
    filename: "sodium.jar",
    display_name: "Sodium",
    description: null,
    loader_type: "mod",
    source: "local",
    source_project_id: null,
    source_version_id: null,
    version_number: "0.5.0",
    checksum_sha512: null,
    size_bytes: 100,
    enabled: true,
    installed_by: null,
    created_at: "2026-06-20T00:00:00Z",
    updated_at: "2026-06-20T00:00:00Z",
    mod_identifier: "sodium",
    side: "both",
    ...overrides,
  };
}

function renderTab() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const result = render(
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <ServerPluginsTab server={server()} communityId={CID} can={allow} />
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { ...result, queryClient };
}

/** Route the tab's GET calls by URL suffix. */
function mockGets({
  plugins,
  validation,
}: {
  plugins: unknown[];
  validation: PluginValidationResponse;
}) {
  mockApi.get.mockImplementation((url: string) => {
    if (url.endsWith("/plugins/validate")) {
      return Promise.resolve(validation);
    }
    if (url.endsWith("/plugins/updates")) {
      return Promise.resolve({ updates: [] });
    }
    if (url.endsWith("/plugins")) {
      return Promise.resolve({ plugins });
    }
    return Promise.resolve({});
  });
}

describe("ServerPluginsTab validation checklist", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows the all-clear message when there are no findings", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("No issues found.")).toBeInTheDocument();
    });
  });

  it("reports a missing required dependency by display name", async () => {
    mockGets({
      plugins: [plugin()],
      validation: {
        ...EMPTY_VALIDATION,
        missing_deps: [
          {
            mod_id: "sodium",
            depends_on: "fabric-api",
            version_range: ">=0.90.0",
            disabled: false,
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      expect(
        screen.getByText(/Sodium requires fabric-api/),
      ).toBeInTheDocument();
    });
  });

  it("says that only one copy of a dependency is loaded", async () => {
    mockGets({
      plugins: [plugin()],
      validation: {
        ...EMPTY_VALIDATION,
        version_unsatisfied: [
          {
            mod_id: "sodium",
            depends_on: "lib",
            version_range: "<2.0.0",
            present_version: "1.0.0, 2.0.0",
            exclusive_ranges: true,
          },
        ],
      },
    });
    renderTab();

    expect(
      await screen.findByText(
        "Sodium requires lib (<2.0.0). Others require versions outside that range, and only one copy of lib is loaded. Installed: 1.0.0, 2.0.0.",
      ),
    ).toBeInTheDocument();
  });

  it("reports a missing Modrinth catalog dependency by its title", async () => {
    mockGets({
      plugins: [
        plugin({ display_name: "Roughly Enough Items", mod_identifier: "rei" }),
      ],
      validation: {
        ...EMPTY_VALIDATION,
        missing_catalog_deps: [
          {
            mod_id: "rei",
            project_id: "lhGA9TYQ",
            slug: "architectury-api",
            title: "Architectury",
            disabled: false,
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      expect(
        screen.getByText(/Roughly Enough Items requires Architectury/),
      ).toBeInTheDocument();
    });
  });

  it("falls back to the project id when no catalog label was captured", async () => {
    mockGets({
      plugins: [plugin({ mod_identifier: "rei" })],
      validation: {
        ...EMPTY_VALIDATION,
        missing_catalog_deps: [
          {
            mod_id: "rei",
            project_id: "lhGA9TYQ",
            slug: null,
            title: null,
            disabled: false,
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText(/requires lhGA9TYQ/)).toBeInTheDocument();
    });
  });

  it("reports an MC-version mismatch", async () => {
    mockGets({
      plugins: [plugin()],
      validation: {
        ...EMPTY_VALIDATION,
        mc_mismatch: [
          {
            mod_id: "sodium",
            mod_mc_versions: ["1.20.4"],
            server_mc_version: "1.21",
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      expect(
        screen.getByText(/Sodium does not list MC 1.21/),
      ).toBeInTheDocument();
    });
  });

  it("omits parentheses when version_range is empty (#1339)", async () => {
    mockGets({
      plugins: [plugin()],
      validation: {
        ...EMPTY_VALIDATION,
        missing_deps: [
          {
            mod_id: "sodium",
            depends_on: "Vault",
            version_range: "",
            disabled: false,
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      const el = screen.getByText(/Sodium requires Vault/);
      expect(el).toBeInTheDocument();
      expect(el.textContent).not.toContain("()");
      expect(el.textContent).toBe(
        "Sodium requires Vault, which is not installed.",
      );
    });
  });

  it("still shows the range in parentheses when version_range is set (#1339)", async () => {
    mockGets({
      plugins: [plugin()],
      validation: {
        ...EMPTY_VALIDATION,
        missing_deps: [
          {
            mod_id: "sodium",
            depends_on: "fabric-api",
            version_range: ">=0.90.0",
            disabled: false,
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      expect(
        screen.getByText(
          "Sodium requires fabric-api (>=0.90.0), which is not installed.",
        ),
      ).toBeInTheDocument();
    });
  });

  it("says a dependency only a disabled plugin provides is installed but disabled (#4744)", async () => {
    mockGets({
      plugins: [plugin()],
      validation: {
        ...EMPTY_VALIDATION,
        missing_deps: [
          {
            mod_id: "sodium",
            depends_on: "fabric-api",
            version_range: ">=0.90.0",
            disabled: true,
          },
        ],
        missing_catalog_deps: [
          {
            mod_id: "sodium",
            project_id: "P7dR8mSH",
            slug: "fabric-api",
            title: "Fabric API",
            disabled: true,
          },
        ],
      },
    });
    renderTab();
    expect(
      await screen.findByText(
        "Sodium requires fabric-api (>=0.90.0), which is installed but disabled.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Sodium requires Fabric API, which is installed but disabled.",
      ),
    ).toBeInTheDocument();
  });

  it("does not render the checklist when no plugins are installed", async () => {
    mockGets({ plugins: [], validation: EMPTY_VALIDATION });
    renderTab();
    await waitFor(() => {
      // The fabric fixture manages mods, so the empty state names "mods".
      expect(screen.getByText("No mods installed.")).toBeInTheDocument();
    });
    expect(
      screen.queryByText("Dependencies & compatibility"),
    ).not.toBeInTheDocument();
  });

  it("renders $-patterns in plugin names literally (#1406)", async () => {
    mockGets({
      plugins: [
        plugin({ display_name: "Cash$&Money", mod_identifier: "cashmod" }),
      ],
      validation: {
        ...EMPTY_VALIDATION,
        missing_deps: [
          {
            mod_id: "cashmod",
            depends_on: "fabric-api",
            version_range: "",
            disabled: false,
          },
        ],
      },
    });
    renderTab();
    await waitFor(() => {
      expect(
        screen.getByText(/Cash\$&Money requires fabric-api/),
      ).toBeInTheDocument();
    });
  });
});

describe("ServerPluginsTab loader-aware noun (#1320)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function renderTabFor(serverType: string) {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ToastProvider>
            <ServerPluginsTab
              server={server({ server_type: serverType })}
              communityId={CID}
              can={allow}
            />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
  }

  it("names the empty-state 'mods' for a fabric server", async () => {
    mockGets({ plugins: [], validation: EMPTY_VALIDATION });
    renderTabFor("fabric");
    await waitFor(() => {
      expect(screen.getByText("No mods installed.")).toBeInTheDocument();
    });
  });

  it("names the empty-state 'mods' for a forge server", async () => {
    mockGets({ plugins: [], validation: EMPTY_VALIDATION });
    renderTabFor("forge");
    await waitFor(() => {
      expect(screen.getByText("No mods installed.")).toBeInTheDocument();
    });
  });

  it("names the empty-state 'plugins' for a paper server", async () => {
    mockGets({ plugins: [], validation: EMPTY_VALIDATION });
    renderTabFor("paper");
    await waitFor(() => {
      expect(screen.getByText("No plugins installed.")).toBeInTheDocument();
    });
  });

  // The Resolve dialog's conflict line names a mod on a mod server.
  it.each([
    [
      "en",
      "fabric",
      "indium cannot be installed — it conflicts with another mod.",
    ],
    [
      "en",
      "forge",
      "indium cannot be installed — it conflicts with another mod.",
    ],
    [
      "ja",
      "fabric",
      "indium はインストールできません（他のModと競合します）。",
    ],
    [
      "en",
      "paper",
      "indium cannot be installed — it conflicts with another plugin.",
    ],
  ] as const)(
    "names the conflicting content in the Resolve dialog (%s, %s)",
    async (language, serverType, line) => {
      mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
      mockApi.post.mockResolvedValue({
        entries: [
          {
            dep_identifier: "indium",
            kind: "manifest",
            required_range: "",
            status: "needs_import",
            will_import: {
              project_id: "INDIUM",
              version_id: "V1",
              slug: "indium",
              version_number: "1.0.0",
            },
            depth: 0,
            required_by: null,
            blocked: true,
            conflicting: true,
            disabled_providers: [],
          },
        ],
        validation: EMPTY_VALIDATION,
      });
      setLanguage(language);
      try {
        renderTabFor(serverType);
        fireEvent.click(await screen.findByText(t("plugins.resolve.action")));
        expect(await screen.findByText(line)).toBeInTheDocument();
      } finally {
        act(() => {
          setLanguage("en");
        });
      }
    },
  );
});

describe("ServerPluginsTab action-button alignment (#1320)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  /** A minimal latest_version payload to mark a plugin as update-available. */
  const LATEST_VERSION = {
    date_published: "2026-06-20T00:00:00Z",
    dependencies: [],
    files: [],
    game_versions: ["1.21"],
    loaders: ["fabric"],
    name: "Sodium 0.6.0",
    version_id: "v-new",
    version_number: "0.6.0",
  };

  // One plugin has an update available, the other does not. The update row
  // renders a real "Update" button; the other reserves an inert placeholder so
  // the always-present actions stay column-aligned across rows.
  function mockGetsWithUpdate() {
    const updated = plugin({ id: "p1", display_name: "Sodium" });
    mockApi.get.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({
          updates: [{ plugin: updated, latest_version: LATEST_VERSION }],
        });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({
          plugins: [updated, plugin({ id: "p2", display_name: "Lithium" })],
        });
      }
      return Promise.resolve({});
    });
  }

  it("keeps the action column aligned: real Update button on the update row, an inert placeholder otherwise", async () => {
    mockGetsWithUpdate();
    renderTab();

    await waitFor(() => {
      expect(screen.getByText("Lithium")).toBeInTheDocument();
    });

    // The update-available row renders a real, clickable Update button.
    const updateButtons = screen
      .getAllByText("Update")
      .filter((el) => el.tagName === "BUTTON");
    expect(updateButtons).toHaveLength(1);

    // The non-update row reserves an inert placeholder of the same width so the
    // following Remove button stays column-aligned (not a clickable button).
    const updatePlaceholders = screen
      .getAllByText("Update")
      .filter(
        (el) =>
          el.tagName === "SPAN" && el.classList.contains("row-actions-spacer"),
      );
    expect(updatePlaceholders).toHaveLength(1);
  });
});

describe("ServerPluginsTab side + client modpack (issue #1308)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders a side override control reflecting the plugin's side", async () => {
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    const select = await screen.findByLabelText<HTMLSelectElement>("Runs on");
    expect(select.value).toBe("client");
  });

  it("keeps the focus on the side control, held while it is sent (#5874)", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockReturnValue(new Promise(() => {}));
    renderTab();
    const side = await screen.findByLabelText(t("plugins.side.label"));

    fireEvent.change(side, { target: { value: "server" } });
    const apply = screen.getByRole("button", { name: t("plugins.side.apply") });
    act(() => apply.focus());
    fireEvent.click(apply);
    // Apply goes once the side is saved, so the select takes the focus from it.
    expect(side).toHaveFocus();
    await waitFor(() => expect(side).toHaveAttribute("aria-disabled", "true"));
    // The browser takes the focus off a natively disabled control.
    expect(side).toBeEnabled();
    // Each opens the list or changes the value, unless it is prevented.
    expect(fireEvent.mouseDown(side)).toBe(false);
    expect(fireEvent.keyDown(side, { key: "ArrowDown" })).toBe(false);
    expect(fireEvent.keyDown(side, { key: "Tab" })).toBe(true);
  });

  it("posts the chosen side once, on Apply", async () => {
    mockGets({
      plugins: [plugin({ side: "both" })],
      validation: EMPTY_VALIDATION,
    });
    mockApi.post.mockImplementation(() => {
      mockGets({
        plugins: [plugin({ side: "client" })],
        validation: EMPTY_VALIDATION,
      });
      return Promise.resolve(plugin({ side: "client" }));
    });
    renderTab();
    const select = await screen.findByLabelText<HTMLSelectElement>("Runs on");
    const name = t("plugins.side.apply");
    expect(screen.queryByRole("button", { name })).toBeNull();

    // An arrow key on the closed select fires a change, so two of them pass
    // through Server on the way from Both to Client.
    fireEvent.change(select, { target: { value: "server" } });
    fireEvent.change(select, { target: { value: "client" } });
    // A write on change would have reached the API by now.
    await act(async () => {});
    expect(mockApi.post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name })).toBeNull(),
    );
    expect(select).toHaveValue("client");
    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(mockApi.post).toHaveBeenCalledWith(
      expect.stringContaining("/plugins/p1/side"),
      { body: JSON.stringify({ side: "client" }) },
    );
  });

  it("sends one write for a second click on Apply before the list is read again", async () => {
    mockGets({
      plugins: [plugin({ side: "both" })],
      validation: EMPTY_VALIDATION,
    });
    mockApi.post.mockImplementation(() => {
      mockApi.get.mockImplementation(() => new Promise(() => {}));
      return Promise.resolve(plugin({ side: "client" }));
    });
    renderTab();
    const select = await screen.findByLabelText<HTMLSelectElement>("Runs on");
    fireEvent.change(select, { target: { value: "client" } });
    const apply = screen.getByRole("button", { name: t("plugins.side.apply") });

    fireEvent.click(apply);
    await screen.findByText(
      t("plugins.sideUpdated").replaceAll("{Noun}", "Mod"),
    );
    await waitFor(() =>
      expect(select).not.toHaveAttribute("aria-disabled", "true"),
    );
    fireEvent.click(apply);
    // A second write would have reached the API by now.
    await act(async () => {});

    expect(mockApi.post).toHaveBeenCalledTimes(1);
    expect(apply).not.toBeInTheDocument();
    expect(select).toHaveValue("client");
  });

  it("shows the download button when client mods exist and downloads", async () => {
    mockDownload.downloadFile.mockResolvedValue(undefined);
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    const button = await screen.findByText("Download client modpack");
    const { fireEvent } = await import("@testing-library/react");
    fireEvent.click(button);
    await waitFor(() => {
      expect(mockDownload.downloadFile).toHaveBeenCalledWith(
        expect.stringContaining("/client-mods/download"),
        "mods.zip",
      );
    });
  });

  it("names the size when the client modpack exceeds the download cap", async () => {
    const size = 600 * 1024 * 1024;
    mockDownload.downloadFile.mockRejectedValue(
      new DownloadTooLargeError(size),
    );
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    const button = await screen.findByText("Download client modpack");
    fireEvent.click(button);

    expect(
      await screen.findByText(
        t("plugins.error.downloadTooLarge", { size: humanizeBytes(size) }),
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("plugins.error.generic")),
    ).not.toBeInTheDocument();
  });

  it("hides the download button when no client mods exist", async () => {
    mockGets({
      plugins: [plugin({ side: "server" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    expect(
      screen.queryByText("Download client modpack"),
    ).not.toBeInTheDocument();
  });
});

describe("ServerPluginsTab .mrpack download (#4990)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function renderTabWith(serverType: string, can: Can = allow) {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ToastProvider>
            <ServerPluginsTab
              server={server({ server_type: serverType })}
              communityId={CID}
              can={can}
            />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
  }

  it("offers a reader without plugin:manage the .mrpack, saved under the server's name", async () => {
    mockDownload.downloadFile.mockResolvedValue(undefined);
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTabWith("fabric", (code) => code === "plugin:read");
    fireEvent.click(await screen.findByText("Download .mrpack"));
    await waitFor(() => {
      expect(mockDownload.downloadFile).toHaveBeenCalledWith(
        expect.stringContaining(`/servers/${SID}/client-mods/mrpack`),
        "srv.mrpack",
      );
    });
  });

  // The route lists a loader for Fabric and Forge only: on any other type the
  // button would only fetch a 422.
  it.each([
    ["fabric", "client", true],
    ["forge", "both", true],
    ["fabric", "server", false],
    ["paper", "client", false],
    ["neoforge", "client", false],
  ])(
    "on a %s server with a %s-side mod, shows it: %s",
    async (serverType, side, shown) => {
      mockGets({ plugins: [plugin({ side })], validation: EMPTY_VALIDATION });
      renderTabWith(serverType);
      await waitFor(() => {
        expect(screen.getByText("Sodium")).toBeInTheDocument();
      });
      expect(screen.queryByText("Download .mrpack") !== null).toBe(shown);
    },
  );

  it("says the loader's version could not be resolved on a 503 catalog_unavailable", async () => {
    mockDownload.downloadFile.mockRejectedValue(
      new ApiError(503, { reason: "catalog_unavailable" }),
    );
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTabWith("fabric");
    fireEvent.click(await screen.findByText("Download .mrpack"));
    expect(
      await screen.findByText(t("plugins.error.catalogUnavailable")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("plugins.error.generic")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerPluginsTab client-modpack download with jars missing (#5836)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each(["Download client modpack", "Download .mrpack"])(
    "%s names every mod whose jar is missing, and marks its row",
    async (label) => {
      mockDownload.downloadFile.mockRejectedValue(
        new ApiError(409, {
          reason: "plugin_jar_missing",
          plugins: [
            { id: "p1", display_name: "Sodium" },
            { id: "p3", display_name: "{noun} $& Menu" },
          ],
        }),
      );
      mockGets({
        plugins: [
          plugin({ side: "client" }),
          plugin({ id: "p2", display_name: "Lithium", side: "client" }),
          plugin({ id: "p3", display_name: "{noun} $& Menu", side: "client" }),
        ],
        validation: EMPTY_VALIDATION,
      });
      renderTab();
      fireEvent.click(await screen.findByText(label));

      expect(
        await screen.findByText(/Sodium, \{noun\} \$& Menu/),
      ).toHaveTextContent(/stored file is missing.*Remove each/);
      const marked = screen.getAllByText(t("plugins.jarMissing"));
      expect(
        marked.map((mark) => mark.closest("td")?.querySelector("strong")),
      ).toEqual([
        screen.getByText("Sodium"),
        screen.getByText("{noun} $& Menu", { selector: "strong" }),
      ]);
    },
  );
});

describe("ServerPluginsTab client-modpack download that answers 404 (#5102)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  // The client-mods routes answer 404 not_found alike for a server that is
  // gone and for a caller no longer a member of its community.
  it.each(["Download client modpack", "Download .mrpack"])(
    "%s on a 404 names the server, not a mod",
    async (label) => {
      mockDownload.downloadFile.mockRejectedValue(
        new ApiError(404, { reason: "not_found" }),
      );
      mockGets({
        plugins: [plugin({ side: "client" })],
        validation: EMPTY_VALIDATION,
      });
      renderTab();
      fireEvent.click(await screen.findByText(label));
      expect(
        await screen.findByText(t("plugins.error.serverNotFound")),
      ).toBeInTheDocument();
      expect(
        screen.queryByText("Mod not found. It may have been removed."),
      ).not.toBeInTheDocument();
    },
  );
});

describe("ServerPluginsTab dependency resolution (issue #1309)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const RESOLVE_PLAN = {
    entries: [
      {
        dep_identifier: "fabric-api",
        required_range: ">=0.90.0",
        status: "needs_import",
        will_import: {
          project_id: "P_FABRICAPI",
          version_id: "V1",
          slug: "fabric-api",
          version_number: "0.92.0",
        },
        depth: 0,
        required_by: null,
        blocked: false,
      },
    ],
    validation: EMPTY_VALIDATION,
  };

  it("shows the planned imports and applies on confirm", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve/apply")) {
        return Promise.resolve({
          plan: RESOLVE_PLAN,
          installed: [],
          failed: [],
        });
      }
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve(RESOLVE_PLAN);
      }
      return Promise.resolve({});
    });
    renderTab();

    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resolve dependencies"));

    await waitFor(() => {
      expect(
        screen.getByText(/fabric-api → fabric-api 0.92.0/),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText("Install dependencies"));
    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        expect.stringContaining("/plugins/resolve/apply"),
      );
    });
  });

  it("sums the plan up in the line that said it was being computed", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockResolvedValue(RESOLVE_PLAN);
    renderTab();
    fireEvent.click(await screen.findByText(t("plugins.resolve.action")));
    const status = within(screen.getByRole("dialog")).getByRole("status");
    expect(status).toHaveTextContent(t("plugins.resolve.loading"));

    await waitFor(() =>
      expect(status).toHaveTextContent(
        `${t("plugins.resolve.importsHeading")}: 1`,
      ),
    );
    expect(status).toBeInTheDocument();
  });

  it("moves the focus from Retry to the plan it asked for (#5909)", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockRejectedValueOnce(new ApiError(502, { reason: "x" }));
    mockApi.post.mockResolvedValue(RESOLVE_PLAN);
    renderTab();
    fireEvent.click(await screen.findByText(t("plugins.resolve.action")));
    const retry = await screen.findByRole("button", {
      name: t("plugins.resolve.retry"),
    });
    act(() => retry.focus());
    fireEvent.click(retry);
    const region = screen.getByRole("group", {
      name: t("plugins.resolve.plan"),
    });
    expect(region).toHaveFocus();

    const heading = await screen.findByRole("heading", {
      name: t("plugins.resolve.importsHeading"),
    });
    expect(region).toHaveFocus();
    expect(region).toHaveAccessibleName(t("plugins.resolve.plan"));
    expect(region).toContainElement(heading);
  });

  it("refetches the list after an apply a storage outage stopped (#3317)", async () => {
    // The apply installed the dep, then met the outage: the list the API
    // serves afterwards holds the dep it installed.
    let plugins = [plugin()];
    mockApi.get.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins });
      }
      return Promise.resolve({});
    });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve/apply")) {
        plugins = [
          plugin(),
          plugin({ id: "p2", display_name: "Fabric API", rel_path: "x" }),
        ];
        return Promise.reject(
          new ApiError(503, { reason: "storage_unavailable" }),
        );
      }
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve(RESOLVE_PLAN);
      }
      return Promise.resolve({});
    });
    renderTab();

    fireEvent.click(await screen.findByText("Resolve dependencies"));
    await screen.findByText(/fabric-api → fabric-api 0.92.0/);
    fireEvent.click(screen.getByText("Install dependencies"));

    expect(
      await screen.findByText(t("plugins.error.storageUnavailable")),
    ).toBeInTheDocument();
    expect(await screen.findByText("Fabric API")).toBeInTheDocument();
  });

  it("surfaces a blocked conflict and disables apply", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve({
          entries: [
            {
              dep_identifier: "fabric-api",
              required_range: "",
              status: "needs_import",
              will_import: {
                project_id: "P",
                version_id: "V1",
                slug: "fabric-api",
                version_number: "0.92.0",
              },
              depth: 0,
              required_by: null,
              blocked: true,
              conflicting: true,
            },
          ],
          validation: EMPTY_VALIDATION,
        });
      }
      return Promise.resolve({});
    });
    renderTab();

    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resolve dependencies"));

    await waitFor(() => {
      expect(screen.getByText("Blocked by conflicts")).toBeInTheDocument();
    });
    // No importable deps -> the apply button is disabled.
    expect(
      screen.getByText("Install dependencies").closest("button"),
    ).toBeDisabled();
  });

  it("labels a catalog-incompatible block with the project slug", async () => {
    // A catalog-incompatible block carries a project_id as its dep_identifier;
    // the readable label comes from will_import.slug.
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve({
          entries: [
            {
              dep_identifier: "ARCHPROJECTID",
              required_range: "",
              status: "needs_import",
              will_import: {
                project_id: "ARCHPROJECTID",
                version_id: "V1",
                slug: "architectury",
                version_number: "9.0.0",
              },
              depth: 0,
              required_by: null,
              blocked: true,
              conflicting: true,
            },
          ],
          validation: EMPTY_VALIDATION,
        });
      }
      return Promise.resolve({});
    });
    renderTab();

    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Resolve dependencies"));

    await waitFor(() => {
      expect(
        screen.getByText(/architectury cannot be installed/),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/ARCHPROJECTID/)).not.toBeInTheDocument();
  });

  // The plans the API gives when fabric-api, which a rival conflicts with,
  // requires a project: that entry is blocked as an orphan.
  const BLOCKED_FABRIC_API = {
    dep_identifier: "fabric-api",
    kind: "manifest",
    required_range: "",
    status: "needs_import",
    will_import: {
      project_id: "FABRICAPI",
      version_id: "VER1",
      slug: "fabric-api",
      version_number: "0.92.0",
    },
    depth: 0,
    required_by: null,
    blocked: true,
    conflicting: true,
    disabled_providers: [],
  };
  const ORPHAN = {
    kind: "catalog",
    required_range: "",
    depth: 1,
    required_by: "fabric-api",
    blocked: true,
    conflicting: false,
    disabled_providers: [],
  };

  // The plan's second entry is `entry` over ORPHAN's fields.
  const openResolvePlan = async (entry: Record<string, unknown>) => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve({
          entries: [BLOCKED_FABRIC_API, { ...ORPHAN, ...entry }],
          validation: EMPTY_VALIDATION,
        });
      }
      return Promise.resolve({});
    });
    renderTab();
    fireEvent.click(await screen.findByText("Resolve dependencies"));
    await screen.findByText(/fabric-api cannot be installed/);
  };

  // The server already has the project.
  const SATISFIED_ORPHAN = {
    dep_identifier: "DEEPLIB",
    status: "already_satisfied",
    will_import: null,
  };

  it("keeps a blocked installed dependency out of Already satisfied (#5028)", async () => {
    await openResolvePlan(SATISFIED_ORPHAN);

    expect(screen.queryByText("Already satisfied")).not.toBeInTheDocument();
  });

  it("does not say a blocked installed dependency cannot be installed (#5028)", async () => {
    await openResolvePlan(SATISFIED_ORPHAN);

    expect(
      screen.queryByText(/DEEPLIB cannot be installed/),
    ).not.toBeInTheDocument();
  });

  it("does not say an orphan of a blocked import conflicts (#5028)", async () => {
    // The catalog has the project, and nothing conflicts with it.
    await openResolvePlan({
      dep_identifier: "CHILDLIB",
      status: "needs_import",
      will_import: {
        project_id: "CHILDLIB",
        version_id: "CHILDV1",
        slug: "child-lib",
        version_number: "2.0.0",
      },
    });

    expect(screen.queryByText(/child-lib .*conflicts/)).not.toBeInTheDocument();
  });

  it("does not say an import conflicts with an installed plugin (#5028)", async () => {
    // Modrinth marks fabric-api and cloth-config, both to be imported,
    // incompatible with each other: neither conflicts with an installed one.
    await openResolvePlan({
      ...BLOCKED_FABRIC_API,
      dep_identifier: "cloth-config",
      will_import: {
        project_id: "CLOTHCFG",
        version_id: "CLOTHV1",
        slug: "cloth-config",
        version_number: "13.0.0",
      },
    });

    expect(screen.getByText(/cloth-config cannot be installed/)).toBeVisible();
    expect(
      screen.queryAllByText(/installed plugin/).map((e) => e.textContent),
    ).toEqual([]);
  });

  it("lists a dependency to enable instead of the all-clear (#4744)", async () => {
    // The plan the API gives when Sodium requires Fabric API by mod id, by a
    // mod id the jar provides and by catalog project, and the only Fabric API
    // jar, uploaded by hand, is disabled: one entry each, all naming that jar.
    mockGets({
      plugins: [
        plugin(),
        plugin({
          id: "p2",
          display_name: "fabric-api-0.92.2+1.20.4",
          mod_identifier: "fabric-api",
          enabled: false,
          rel_path: "mods/fabric-api-0.92.2+1.20.4.jar.disabled",
        }),
      ],
      validation: EMPTY_VALIDATION,
    });
    const needsEnable = {
      required_range: "",
      status: "needs_enable",
      will_import: null,
      depth: 0,
      required_by: null,
      blocked: false,
      disabled_providers: ["fabric-api-0.92.2+1.20.4"],
    };
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve({
          entries: [
            { ...needsEnable, dep_identifier: "fabric-api" },
            { ...needsEnable, dep_identifier: "fabric-networking-api-v1" },
            { ...needsEnable, dep_identifier: "P7dR8mSH" },
          ],
          validation: EMPTY_VALIDATION,
        });
      }
      return Promise.resolve({});
    });
    renderTab();

    fireEvent.click(await screen.findByText("Resolve dependencies"));

    expect(
      await screen.findByText("Installed but disabled"),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText("fabric-api-0.92.2+1.20.4 — enable it in the list."),
    ).toHaveLength(1);
    expect(
      screen.queryByText(/fabric-networking-api-v1|P7dR8mSH/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(t("plugins.resolve.nothing")),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["needs_server_side", "Installed for the client only"],
    ["needs_client_side", "Installed for the server only"],
  ])(
    "names a plugin that must be put on both sides: %s",
    async (status, heading) => {
      mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
      mockApi.post.mockResolvedValue({
        entries: ["fabric-api", "P7dR8mSH"].map((dep_identifier) => ({
          dep_identifier,
          required_range: "",
          status,
          will_import: null,
          depth: 0,
          required_by: null,
          blocked: false,
          disabled_providers: [],
          client_providers:
            status === "needs_server_side" ? ["Fabric API"] : [],
          server_providers:
            status === "needs_client_side" ? ["Fabric API"] : [],
        })),
        validation: EMPTY_VALIDATION,
      });
      renderTab();

      fireEvent.click(await screen.findByText("Resolve dependencies"));

      expect(await screen.findByText(heading)).toBeInTheDocument();
      expect(
        screen.getAllByText("Fabric API — set Runs on to Both in the list."),
      ).toHaveLength(1);
      expect(
        screen.queryByText(t("plugins.resolve.nothing")),
      ).not.toBeInTheDocument();
    },
  );

  it("shows the range of a requirer no version meets beside the import", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    const entry = {
      dep_identifier: "fabric-api",
      kind: "manifest",
      depth: 0,
      required_by: null,
      blocked: false,
      conflicting: false,
      disabled_providers: [],
      client_providers: [],
      out_of_range_providers: [],
    };
    mockApi.post.mockResolvedValue({
      entries: [
        {
          ...entry,
          required_range: ">=0.90.0",
          status: "needs_import",
          will_import: {
            project_id: "P7dR8mSH",
            version_id: "v1",
            slug: "fabric-api",
            version_number: "0.92.0",
          },
        },
        {
          ...entry,
          required_range: "<0.1.0",
          status: "unresolvable",
          will_import: null,
        },
        {
          ...entry,
          dep_identifier: "lib",
          required_range: "<2.0.0 & >=3.0.0",
          status: "unresolvable",
          will_import: null,
          exclusive_ranges: true,
        },
      ],
      validation: EMPTY_VALIDATION,
    });
    renderTab();

    fireEvent.click(await screen.findByText("Resolve dependencies"));

    expect(
      await screen.findByText(
        "fabric-api (<0.1.0) — no Modrinth version can be installed to meet it.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("fabric-api → fabric-api 0.92.0"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "lib (<2.0.0 & >=3.0.0) — these ranges exclude each other: no one version meets them all.",
      ),
    ).toBeInTheDocument();
  });

  it("names an installed copy at a version outside the range", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockResolvedValue({
      entries: [
        {
          dep_identifier: "fabric-api",
          kind: "manifest",
          required_range: ">=0.90.0",
          status: "needs_other_version",
          will_import: null,
          depth: 0,
          required_by: null,
          blocked: false,
          conflicting: false,
          disabled_providers: [],
          client_providers: [],
          out_of_range_providers: ["Fabric API"],
        },
      ],
      validation: EMPTY_VALIDATION,
    });
    renderTab();

    fireEvent.click(await screen.findByText("Resolve dependencies"));

    expect(
      await screen.findByText(
        "Fabric API — fabric-api must be >=0.90.0. Update or replace it in the list.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("plugins.resolve.nothing")),
    ).not.toBeInTheDocument();
  });

  it("labels each row of an id the plan holds in both kinds (#5019)", async () => {
    // A jar declares project P7dR8mSH's id as a manifest dependency, which
    // no Modrinth version meets, and another plugin's catalog dependency on
    // that project will be installed: two rows in two sections.
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    const row = {
      dep_identifier: "P7dR8mSH",
      required_range: "",
      depth: 0,
      required_by: null,
      blocked: false,
      disabled_providers: [],
    };
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve")) {
        return Promise.resolve({
          entries: [
            {
              ...row,
              kind: "manifest",
              status: "unresolvable",
              will_import: null,
            },
            {
              ...row,
              kind: "catalog",
              status: "needs_import",
              will_import: {
                project_id: "P7dR8mSH",
                version_id: "V3",
                slug: "the-slug",
                version_number: "3.0.0",
              },
            },
          ],
          validation: EMPTY_VALIDATION,
        });
      }
      return Promise.resolve({});
    });
    renderTab();

    fireEvent.click(await screen.findByText("Resolve dependencies"));

    expect(
      await screen.findByText(
        "P7dR8mSH (Modrinth dependency) → the-slug 3.0.0",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "P7dR8mSH (JAR dependency) — no Modrinth version can be installed to meet it.",
      ),
    ).toBeInTheDocument();
  });

  it("reports a plan that could not be computed as an error, not the all-clear (#4780)", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/resolve")) {
        return Promise.reject(
          new ApiError(502, { reason: "catalog_upstream_failed" }),
        );
      }
      return Promise.resolve({});
    });
    renderTab();

    fireEvent.click(await screen.findByText("Resolve dependencies"));

    const dialog = screen.getByRole("dialog");
    expect(
      await within(dialog).findByText(t("plugins.error.catalogUpstreamFailed")),
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByText(t("plugins.resolve.nothing")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerPluginsTab Paper: no side column, no download button (issue #1342)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function renderTabFor(serverType: string) {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ToastProvider>
            <ServerPluginsTab
              server={server({ server_type: serverType })}
              communityId={CID}
              can={allow}
            />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
  }

  it("hides the side column on a paper server", async () => {
    mockGets({
      plugins: [plugin({ side: "server" })],
      validation: EMPTY_VALIDATION,
    });
    renderTabFor("paper");
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    expect(
      screen.queryByText("Runs on", { selector: "th" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Runs on")).not.toBeInTheDocument();
  });

  it("hides the download button on a paper server even with client-side plugins", async () => {
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTabFor("paper");
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    expect(
      screen.queryByText("Download client modpack"),
    ).not.toBeInTheDocument();
  });

  it("shows the side column on a fabric server", async () => {
    mockGets({
      plugins: [plugin({ side: "both" })],
      validation: EMPTY_VALIDATION,
    });
    renderTabFor("fabric");
    const select = await screen.findByLabelText<HTMLSelectElement>("Runs on");
    expect(select).toBeInTheDocument();
  });

  it("shows the download button on a fabric server with client mods", async () => {
    mockDownload.downloadFile.mockResolvedValue(undefined);
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTabFor("fabric");
    const button = await screen.findByText("Download client modpack");
    expect(button).toBeInTheDocument();
  });
});

describe("ServerPluginsTab error presentation glue", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  async function triggerUploadError(error: ApiError) {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockPostFormWithProgress.mockRejectedValue(error);
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    const file = new File(["x"], "test.jar", {
      type: "application/java-archive",
    });
    fireEvent.change(input, { target: { files: [file] } });
  }

  it("renders the mapper-selected message with the loader-aware noun", async () => {
    await triggerUploadError(
      new ApiError(409, { reason: "plugin_already_exists" }),
    );

    expect(
      await screen.findByText(
        "A mod with the same name or project is already installed.",
      ),
    ).toBeInTheDocument();
  });

  // The user can rename the file they uploaded.
  it("tells a refused upload's file name to rename the file", async () => {
    await triggerUploadError(new ApiError(422, { reason: "invalid_filename" }));

    expect(
      await screen.findByText(
        t("plugins.error.invalidFilename").replace("{noun}", "mod"),
      ),
    ).toBeInTheDocument();
  });

  it("routes a 403 through onForbidden instead of the mapper", async () => {
    await triggerUploadError(
      new ApiError(403, { reason: "forbidden", permission: "plugin:manage" }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "plugin:manage" }),
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("plugins.error.generic")),
    ).not.toBeInTheDocument();
  });
});

// A stop holds its Worker until the final snapshot settles, and the API refuses
// every plugin change until the release (409 server_assigned): the changes are
// held, with the reason.
describe("ServerPluginsTab a stopped server its Worker still holds", () => {
  const held = { assigned_worker_id: "worker-a" };

  beforeEach(() => {
    vi.clearAllMocks();
  });

  function changeButtons() {
    return [
      t("plugins.install"),
      t("plugins.browse"),
      t("plugins.resolve.action"),
      t("plugins.disable"),
      t("plugins.remove"),
    ].map((name) => screen.getByRole("button", { name }));
  }

  it("holds every change with the reason", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <ToastProvider>
            <ServerPluginsTab
              server={server(held)}
              communityId={CID}
              can={allow}
            />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    await screen.findByText("Sodium");
    for (const button of changeButtons()) {
      expect(button).toBeDisabled();
    }
    expect(screen.getByLabelText(t("plugins.side.label"))).toBeDisabled();
    expect(screen.getByText(t("common.serverAssigned"))).toBeInTheDocument();
    expect(
      screen.queryByText(/Stop the server to manage/),
    ).not.toBeInTheDocument();
  });

  // A refusal hold has no bound, so the notice names the refusal.
  it("names the refusal a held server is held for", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <ToastProvider>
            <ServerPluginsTab
              server={server({
                ...held,
                final_snapshot_refusal: "unavailable",
              })}
              communityId={CID}
              can={allow}
            />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );

    await screen.findByText("Sodium");
    expect(
      screen.getByText(t("common.serverHeld.unavailable")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("common.serverAssigned")),
    ).not.toBeInTheDocument();
  });

  describe("on the detail page", () => {
    let restoreWs: () => void;
    beforeEach(() => {
      setAccessToken("tok-1");
      restoreWs = installMockWebSocket();
    });
    afterEach(() => restoreWs());

    it("frees the changes on the release frame", async () => {
      const detail = server({
        ...held,
        name: "survival",
        game_port: 25565,
        observed_at: null,
        config: {},
      });
      mockApi.get.mockImplementation((url: string) => {
        if (url.endsWith("/plugins/validate")) {
          return Promise.resolve(EMPTY_VALIDATION);
        }
        if (url.endsWith("/plugins/updates")) {
          return Promise.resolve({ updates: [] });
        }
        if (url.endsWith("/plugins")) {
          return Promise.resolve({ plugins: [plugin()] });
        }
        if (url === "/api/meta") {
          return Promise.resolve(meta());
        }
        return Promise.resolve(detail);
      });
      render(
        <MemoryRouter initialEntries={[`/communities/${CID}/servers/${SID}`]}>
          <QueryClientProvider
            client={
              new QueryClient({ defaultOptions: { queries: { retry: false } } })
            }
          >
            <ToastProvider>
              <Routes>
                <Route
                  path="/communities/:cid/servers/:sid"
                  element={<ServerDetailPage />}
                />
              </Routes>
            </ToastProvider>
          </QueryClientProvider>
        </MemoryRouter>,
      );
      await screen.findByText("survival");
      fireEvent.click(
        screen.getByRole("tab", { name: t("serverDetail.tab.mods") }),
      );
      await screen.findByText("Sodium");
      for (const button of changeButtons()) {
        expect(button).toBeDisabled();
      }

      act(() => {
        MockWebSocket.last().open();
        MockWebSocket.last().message(
          JSON.stringify({
            stream: "status",
            ts: "t",
            payload: { assigned_worker_id: null },
          }),
        );
      });

      // The frame alone frees them: every REST read still answers worker-a.
      await waitFor(() => {
        for (const button of changeButtons()) {
          expect(button).toBeEnabled();
        }
      });
      expect(
        screen.queryByText(t("common.serverAssigned")),
      ).not.toBeInTheDocument();
    });
  });
});

describe("ServerPluginsTab after a change was answered (#5614)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  /** From now on no read answers. Returns the ends of the paths of the reads sent,
   * sorted. */
  function holdReads(): () => string[] {
    const sent: string[] = [];
    mockApi.get.mockImplementation((url: string) => {
      sent.push(url.split("/").at(-1) ?? "");
      return new Promise(() => {});
    });
    return () => [...sent].sort();
  }

  it.each([
    { action: "plugins.enable", enabled: true, after: "plugins.disable" },
    { action: "plugins.disable", enabled: false, after: "plugins.enable" },
  ] as const)(
    "shows the answer to $action at once, and reads the list and the validation once",
    async ({ action, enabled, after }) => {
      const before = plugin({ enabled: !enabled });
      const other = plugin({ id: "p2", display_name: "Lithium", enabled });
      mockGets({ plugins: [before, other], validation: EMPTY_VALIDATION });
      mockApi.post.mockResolvedValue({ ...before, enabled });
      renderTab();
      await screen.findByText(t("plugins.validation.ok"));
      const sent = holdReads();
      fireEvent.click(screen.getByRole("button", { name: t(action) }));

      await waitFor(() => {
        const buttons = screen.getAllByRole("button", { name: t(after) });
        expect(buttons).toHaveLength(2);
        for (const button of buttons) {
          expect(button).toBeEnabled();
        }
      });
      expect(sent()).toEqual(["plugins", "validate"]);
    },
  );

  it("sends each read once after a remove", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.delete.mockResolvedValue(undefined);
    renderTab();
    await screen.findByText(t("plugins.validation.ok"));
    const sent = holdReads();
    fireEvent.click(screen.getByRole("button", { name: t("plugins.remove") }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: t("plugins.removeDialog.confirm"),
      }),
    );

    await screen.findByText(t("plugins.removed").replaceAll("{Noun}", "Mod"));
    expect(sent()).toEqual(["plugins", "updates", "validate"]);
  });
});

describe("ServerPluginsTab missing jar over a committed change (#3437)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  // The API commits the change, then misses the cached jar and answers 409
  // plugin_jar_missing: the list it serves afterwards holds the committed state.
  function commitThenMissJar(committed: Record<string, unknown>) {
    let current = plugin(
      "enabled" in committed
        ? { enabled: !committed.enabled }
        : { side: "client" },
    );
    mockApi.get.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins: [current] });
      }
      return Promise.resolve({});
    });
    mockApi.post.mockImplementation(() => {
      current = { ...current, ...committed };
      return Promise.reject(
        new ApiError(409, { reason: "plugin_jar_missing" }),
      );
    });
  }

  it.each([
    { action: "plugins.enable", enabled: true, after: "plugins.disable" },
    { action: "plugins.disable", enabled: false, after: "plugins.enable" },
  ] as const)(
    "refetches after $action so the row shows the committed toggle",
    async ({ action, enabled, after }) => {
      commitThenMissJar({ enabled });
      renderTab();
      fireEvent.click(await screen.findByRole("button", { name: t(action) }));

      expect(
        await screen.findByText(
          t("plugins.error.jarMissing").replaceAll("{noun}", "mod"),
        ),
      ).toBeInTheDocument();
      expect(
        await screen.findByRole("button", { name: t(after) }),
      ).toBeInTheDocument();
    },
  );

  it("refetches after a side change so the row shows the committed side", async () => {
    commitThenMissJar({ side: "server" });
    renderTab();
    const select = await screen.findByLabelText<HTMLSelectElement>("Runs on");
    fireEvent.change(select, { target: { value: "server" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("plugins.side.apply") }),
    );

    expect(
      await screen.findByText(
        t("plugins.error.jarMissing").replaceAll("{noun}", "mod"),
      ),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByLabelText<HTMLSelectElement>("Runs on").value).toBe(
        "server",
      );
    });
  });
});

// An enable or disable moves the jar's file to a new name, or writes it there
// from the cache when the working set lacks it. A file, folder or symlink at
// that name that is not a copy of the jar refuses either with 409
// destination_exists, and a symlink there that points out of the server's files
// with 422 invalid_path.
describe("ServerPluginsTab an enable or disable something is in the way of", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each([
    {
      door: "move",
      action: "plugins.disable",
      enabled: true,
      error: new ApiError(409, { reason: "destination_exists" }),
    },
    {
      door: "write from the cache",
      action: "plugins.enable",
      enabled: false,
      error: new ApiError(422, { reason: "invalid_path" }),
    },
  ] as const)(
    "says so when it refuses the $door",
    async ({ action, enabled, error }) => {
      mockGets({
        plugins: [plugin({ enabled })],
        validation: EMPTY_VALIDATION,
      });
      mockApi.post.mockRejectedValue(error);
      renderTab();
      fireEvent.click(await screen.findByRole("button", { name: t(action) }));

      expect(
        await screen.findByText(
          t("plugins.error.inTheWay")
            .replaceAll("{nouns}", "mods")
            .replaceAll("{noun}", "mod"),
        ),
      ).toBeInTheDocument();
    },
  );
});

// Another member removed it first.
describe("ServerPluginsTab a plugin the API no longer has", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("re-reads the list after a remove that finds it gone", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    mockApi.delete.mockImplementation(() => {
      mockGets({ plugins: [], validation: EMPTY_VALIDATION });
      return Promise.reject(new ApiError(404, { reason: "not_found" }));
    });
    renderTab();

    fireEvent.click(
      await screen.findByRole("button", { name: t("plugins.remove") }),
    );
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: t("plugins.removeDialog.confirm"),
      }),
    );

    expect(
      await screen.findByText(
        t("plugins.error.notFound").replaceAll("{Noun}", "Mod"),
      ),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText("Sodium")).not.toBeInTheDocument(),
    );
  });
});

describe("Modrinth modal: popular mods on initial open (issue #1351)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("fires a search with empty query on open and shows popular results", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    // The empty-query catalog search returns popular mods.
    mockApi.get.mockImplementation((url: string) => {
      if (url.includes("/catalog/search")) {
        return Promise.resolve({
          hits: [
            {
              project_id: "PROJ1",
              slug: "sodium",
              title: "Sodium",
              description: "Rendering engine",
              author: "CaffeineMC",
              downloads: 50000,
              icon_url: null,
              categories: [],
              latest_game_versions: ["1.21"],
            },
          ],
          limit: 20,
          offset: 0,
          total_hits: 1,
        });
      }
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins: [plugin()] });
      }
      return Promise.resolve({});
    });
    renderTab();

    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText("Browse Modrinth"));

    // The popular results should appear without typing anything.
    await waitFor(() => {
      // The search result hit shows the title "Sodium" in the search results.
      const hits = screen.getAllByText("Sodium");
      // At least one is in the search results area (the others are in the
      // installed plugins table).
      expect(hits.length).toBeGreaterThanOrEqual(2);
    });
  });
});

describe("ServerPluginsTab announces what a read found (#5891)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("says how a search ended in the line that said it was loading", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    const listed = mockApi.get.getMockImplementation();
    const hit = { project_id: "P", title: "Lithium", downloads: 1 };
    mockApi.get.mockImplementation((url: string) => {
      if (!url.includes("/catalog/search")) {
        return listed?.(url);
      }
      if (url.includes("q=down")) {
        return Promise.reject(
          new ApiError(502, { reason: "catalog_upstream_failed" }),
        );
      }
      return Promise.resolve({
        hits: url.includes("q=zzzz") ? [] : [{ ...hit, icon_url: null }],
      });
    });
    renderTab();
    fireEvent.click(await screen.findByText(t("plugins.browse")));
    const dialog = within(screen.getByRole("dialog"));
    const status = dialog.getByRole("status");
    expect(status).toHaveTextContent(/^Loading/);
    const search = (value: string) =>
      fireEvent.change(dialog.getByRole("textbox"), { target: { value } });

    const found = t("plugins.search.count", { count: 1 });
    await waitFor(() => expect(status).toHaveTextContent(found));
    const popular = status.firstChild;

    // The same count for another search is a new line, so it is announced.
    search("lith");
    await waitFor(() => expect(status.firstChild).not.toBe(popular));
    await waitFor(() => expect(status).toHaveTextContent(found));

    search("zzzz");
    await waitFor(() =>
      expect(status).toHaveTextContent(t("plugins.search.empty")),
    );
    expect(status).toBeInTheDocument();

    search("down");
    expect(await dialog.findByRole("alert")).toHaveTextContent(
      t("plugins.error.catalogUpstreamFailed"),
    );
  });
});

describe("ServerPluginsTab reads that fail (#5732)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const DEPENDENCIES = [
    "the dependencies",
    /\/dependencies$/,
    ["plugins.dependencies"],
  ] as const;
  const SEARCH = [
    "the catalog search",
    /\/catalog\/search/,
    ["plugins.browse"],
  ] as const;
  const PROJECT = [
    "a project",
    /\/catalog\/projects\//,
    ["plugins.browse", "Lithium"],
  ] as const;
  const PLAN = [
    "the plan",
    /\/plugins\/resolve$/,
    ["plugins.resolve.action"],
  ] as const;

  // Opens the read that `path` serves, which fails with `error`.
  async function openFailing(
    path: RegExp,
    clicks: readonly (
      | "plugins.dependencies"
      | "plugins.browse"
      | "plugins.resolve.action"
      | "Lithium"
    )[],
    error: ApiError,
  ) {
    mockGets({
      plugins: [plugin({ source: "modrinth" })],
      validation: EMPTY_VALIDATION,
    });
    const listed = mockApi.get.getMockImplementation();
    const answer = (url: string) => {
      if (path.test(url)) {
        return Promise.reject(error);
      }
      return url.includes("/catalog/search")
        ? Promise.resolve({
            hits: [
              {
                project_id: "P",
                title: "Lithium",
                icon_url: null,
                downloads: 1,
              },
            ],
          })
        : listed?.(url);
    };
    mockApi.get.mockImplementation(answer);
    mockApi.post.mockImplementation(answer);
    renderTab();
    for (const click of clicks) {
      const name = click === "Lithium" ? /Lithium/ : t(click);
      fireEvent.click(await screen.findByRole("button", { name }));
    }
  }

  it.each([DEPENDENCIES, SEARCH, PROJECT])(
    "names Modrinth where %s would show",
    async (_read, path, clicks) => {
      await openFailing(
        path,
        clicks,
        new ApiError(502, { reason: "catalog_upstream_failed" }),
      );

      expect(
        await screen.findByText(t("plugins.error.catalogUpstreamFailed"), {
          selector: ".field-error",
        }),
      ).toBeInTheDocument();
    },
  );

  // Those routes name no plugin, so their 404 is about the server.
  it.each([SEARCH, PROJECT, PLAN])(
    "says that the server is gone where %s would show",
    async (_read, path, clicks) => {
      await openFailing(
        path,
        clicks,
        new ApiError(404, { reason: "not_found" }),
      );

      expect(
        await screen.findByText(t("plugins.error.serverNotFound"), {
          selector: ".field-error",
        }),
      ).toBeInTheDocument();
      expect(screen.queryByText(/not found/)).toBeNull();
    },
  );
});

describe("Modrinth modal: installed version indicator (issue #1350)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  /** Helper to open the browse modal and select a project. */
  function mockBrowseAndDetail({
    plugins: pluginsList,
    projectId,
    versions,
  }: {
    plugins: ReturnType<typeof plugin>[];
    projectId: string;
    versions: {
      version_id: string;
      version_number: string;
      name: string;
      game_versions: string[];
    }[];
  }) {
    mockApi.get.mockImplementation((url: string) => {
      if (url.includes("/catalog/projects/")) {
        return Promise.resolve({
          project: {
            project_id: projectId,
            slug: "sodium",
            title: "Sodium",
            description: "Rendering engine",
            author: "CaffeineMC",
            downloads: 50000,
            icon_url: null,
            categories: [],
            game_versions: ["1.21"],
            loaders: ["fabric"],
            body: "",
          },
          versions: versions.map((v) => ({
            ...v,
            date_published: "2026-06-20T00:00:00Z",
            dependencies: [],
            files: [],
            loaders: ["fabric"],
          })),
        });
      }
      if (url.includes("/catalog/search")) {
        return Promise.resolve({
          hits: [
            {
              project_id: projectId,
              slug: "sodium",
              title: "Sodium",
              description: "Rendering engine",
              author: "CaffeineMC",
              downloads: 50000,
              icon_url: null,
              categories: [],
              latest_game_versions: ["1.21"],
            },
          ],
          limit: 20,
          offset: 0,
          total_hits: 1,
        });
      }
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins: pluginsList });
      }
      return Promise.resolve({});
    });
  }

  it("shows 'Installed' badge on the currently-installed version", async () => {
    const installed = plugin({
      source: "modrinth",
      source_project_id: "PROJ1",
      source_version_id: "V1",
    });
    mockBrowseAndDetail({
      plugins: [installed],
      projectId: "PROJ1",
      versions: [
        {
          version_id: "V1",
          version_number: "0.5.0",
          name: "Sodium 0.5.0",
          game_versions: ["1.21"],
        },
        {
          version_id: "V2",
          version_number: "0.6.0",
          name: "Sodium 0.6.0",
          game_versions: ["1.21"],
        },
      ],
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Browse Modrinth")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Browse Modrinth"));

    await waitFor(() => {
      expect(screen.getByText("Rendering engine")).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByText("Rendering engine").closest("button") as HTMLElement,
    );

    // The installed version shows "Installed" badge, not a button.
    await waitFor(() => {
      expect(screen.getByText("Installed")).toBeInTheDocument();
    });
  });

  // The catalog install refuses a second version of an installed project (409
  // plugin_already_exists), so "Update" takes the row's route.
  it("updates another version of an installed project through the row's update route", async () => {
    const installed = plugin({
      source: "modrinth",
      source_project_id: "PROJ1",
      source_version_id: "V1",
    });
    mockBrowseAndDetail({
      plugins: [installed],
      projectId: "PROJ1",
      versions: [
        {
          version_id: "V1",
          version_number: "0.5.0",
          name: "Sodium 0.5.0",
          game_versions: ["1.21"],
        },
        {
          version_id: "V2",
          version_number: "0.6.0",
          name: "Sodium 0.6.0",
          game_versions: ["1.21"],
        },
      ],
    });
    mockApi.post.mockImplementation((url: string) =>
      url.endsWith("/catalog/install")
        ? Promise.reject(new ApiError(409, { reason: "plugin_already_exists" }))
        : Promise.resolve(installed),
    );
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Browse Modrinth")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Browse Modrinth"));

    await waitFor(() => {
      expect(screen.getByText("Rendering engine")).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByText("Rendering engine").closest("button") as HTMLElement,
    );

    const update = await waitFor(() => {
      const updateButtons = screen
        .getAllByText("Update")
        .filter((el) => el.tagName === "BUTTON");
      expect(updateButtons).toHaveLength(1);
      return updateButtons[0] as HTMLElement;
    });
    fireEvent.click(update);

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        expect.stringContaining("/plugins/p1/update"),
        { body: JSON.stringify({ version_id: "V2" }) },
      );
    });
    expect(mockApi.post).not.toHaveBeenCalledWith(
      expect.stringContaining("/catalog/install"),
      expect.anything(),
    );
  });

  it("marks the new version installed after an update from the project view", async () => {
    const versions = [
      {
        version_id: "V1",
        version_number: "0.5.0",
        name: "Sodium 0.5.0",
        game_versions: ["1.21"],
      },
      {
        version_id: "V2",
        version_number: "0.6.0",
        name: "Sodium 0.6.0",
        game_versions: ["1.21"],
      },
    ];
    mockBrowseAndDetail({
      plugins: [
        plugin({
          source: "modrinth",
          source_project_id: "PROJ1",
          source_version_id: "V1",
        }),
      ],
      projectId: "PROJ1",
      versions,
    });
    mockApi.post.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/p1/update")) {
        // Only a list fetched after the update holds the new version.
        const updated = plugin({
          source: "modrinth",
          source_project_id: "PROJ1",
          source_version_id: "V2",
          version_number: "0.6.0",
        });
        mockBrowseAndDetail({
          plugins: [updated],
          projectId: "PROJ1",
          versions,
        });
        return Promise.resolve(updated);
      }
      return Promise.reject(
        new ApiError(409, { reason: "plugin_already_exists" }),
      );
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Browse Modrinth")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Browse Modrinth"));
    await waitFor(() => {
      expect(screen.getByText("Rendering engine")).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByText("Rendering engine").closest("button") as HTMLElement,
    );
    const update = await waitFor(() => {
      const [button] = screen
        .getAllByText("Update")
        .filter((el) => el.tagName === "BUTTON");
      expect(button).toBeDefined();
      return button as HTMLElement;
    });
    const dialog = update.closest('[role="dialog"]') as HTMLElement;
    fireEvent.click(update);

    expect(
      await screen.findByText(t("plugins.updated").replace("{Noun}", "Mod")),
    ).toBeInTheDocument();
    await waitFor(() => {
      const row = within(dialog)
        .getByText("0.6.0")
        .closest(".plugins-version-row") as HTMLElement;
      expect(within(row).getByText("Installed")).toBeInTheDocument();
    });
  });

  it("shows 'Install' on versions of a not-installed project", async () => {
    mockBrowseAndDetail({
      plugins: [plugin()],
      projectId: "PROJ1",
      versions: [
        {
          version_id: "V1",
          version_number: "0.5.0",
          name: "Sodium 0.5.0",
          game_versions: ["1.21"],
        },
      ],
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Browse Modrinth")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Browse Modrinth"));

    await waitFor(() => {
      expect(screen.getByText("Rendering engine")).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByText("Rendering engine").closest("button") as HTMLElement,
    );

    await waitFor(() => {
      const installButtons = screen
        .getAllByText("Install")
        .filter((el) => el.tagName === "BUTTON");
      expect(installButtons).toHaveLength(1);
    });
    expect(screen.queryByText("Installed")).not.toBeInTheDocument();
  });

  // The user cannot rename a catalog's file, so the toast does not ask them to.
  it("tells a refused catalog file name apart from an upload's", async () => {
    mockBrowseAndDetail({
      plugins: [plugin()],
      projectId: "PROJ1",
      versions: [
        {
          version_id: "V1",
          version_number: "0.5.0",
          name: "Sodium 0.5.0",
          game_versions: ["1.21"],
        },
      ],
    });
    mockApi.post.mockRejectedValue(
      new ApiError(422, { reason: "invalid_filename" }),
    );
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Browse Modrinth")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Browse Modrinth"));
    await waitFor(() => {
      expect(screen.getByText("Rendering engine")).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByText("Rendering engine").closest("button") as HTMLElement,
    );
    const install = await waitFor(() => {
      const [button] = screen
        .getAllByText("Install")
        .filter((el) => el.tagName === "BUTTON");
      expect(button).toBeDefined();
      return button as HTMLElement;
    });
    fireEvent.click(install);

    expect(
      await screen.findByText(
        t("plugins.error.catalogInvalidFilename").replace("{noun}", "mod"),
      ),
    ).toBeInTheDocument();
  });
});

describe("Modrinth modal: simplified version display (issue #1354)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows version_number as primary and game_versions as secondary, without name", async () => {
    mockApi.get.mockImplementation((url: string) => {
      if (url.includes("/catalog/projects/")) {
        return Promise.resolve({
          project: {
            project_id: "PROJ1",
            slug: "sodium",
            title: "Sodium",
            description: "Rendering engine",
            author: "CaffeineMC",
            downloads: 50000,
            icon_url: null,
            categories: [],
            game_versions: ["1.21"],
            loaders: ["fabric"],
            body: "",
          },
          versions: [
            {
              version_id: "V1",
              version_number: "0.8.12-beta.1",
              name: "Sodium 0.8.12-beta.1 for Fabric 1.21.1",
              game_versions: ["1.21", "1.21.1"],
              date_published: "2026-06-20T00:00:00Z",
              dependencies: [],
              files: [],
              loaders: ["fabric"],
            },
          ],
        });
      }
      if (url.includes("/catalog/search")) {
        return Promise.resolve({
          hits: [
            {
              project_id: "PROJ1",
              slug: "sodium",
              title: "Sodium",
              description: "Rendering engine",
              author: "CaffeineMC",
              downloads: 50000,
              icon_url: null,
              categories: [],
              latest_game_versions: ["1.21"],
            },
          ],
          limit: 20,
          offset: 0,
          total_hits: 1,
        });
      }
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins: [plugin()] });
      }
      return Promise.resolve({});
    });

    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Browse Modrinth")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Browse Modrinth"));

    await waitFor(() => {
      expect(screen.getByText("Rendering engine")).toBeInTheDocument();
    });
    fireEvent.click(
      screen.getByText("Rendering engine").closest("button") as HTMLElement,
    );

    await waitFor(() => {
      expect(screen.getByText("0.8.12-beta.1")).toBeInTheDocument();
    });
    // The game versions are displayed as secondary text.
    expect(screen.getByText("1.21, 1.21.1")).toBeInTheDocument();
    // The verbose name is NOT displayed.
    expect(
      screen.queryByText("Sodium 0.8.12-beta.1 for Fabric 1.21.1"),
    ).not.toBeInTheDocument();
  });
});

describe("ServerPluginsTab remove confirmation dialog (#1353)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows a confirmation dialog with the plugin name on remove", async () => {
    mockGets({
      plugins: [plugin({ display_name: "Sodium" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Remove"));
    await waitFor(() => {
      expect(screen.getByText("Remove Sodium?")).toBeInTheDocument();
    });
    expect(
      screen.getByText(
        "This will permanently remove this mod from the server.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps the focus on Remove while it runs, then moves it to the next row (#5874)", async () => {
    const rows = [
      plugin({ id: "p1", display_name: "Sodium" }),
      plugin({ id: "p2", display_name: "Lithium" }),
    ];
    mockGets({ plugins: rows, validation: EMPTY_VALIDATION });
    let answer!: (value: unknown) => void;
    mockApi.delete.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderTab();
    await screen.findByText("Sodium");
    const [first, second] = screen.getAllByRole("button", {
      name: t("plugins.remove"),
    });

    act(() => first.focus());
    fireEvent.click(first);
    const confirm = within(screen.getByRole("dialog")).getByRole("button", {
      name: t("plugins.removeDialog.confirm"),
    });
    act(() => confirm.focus());
    fireEvent.click(confirm);
    // The closed dialog hands it back, though the request disabled it.
    await waitFor(() => expect(first).toHaveAttribute("aria-disabled", "true"));
    expect(first).toBeEnabled();
    expect(first).toHaveFocus();

    mockGets({ plugins: rows.slice(1), validation: EMPTY_VALIDATION });
    await act(async () => answer(undefined));
    await waitFor(() =>
      expect(screen.queryByText("Sodium")).not.toBeInTheDocument(),
    );
    expect(second).toHaveFocus();
  });

  it("does not call the delete API until confirmed", async () => {
    mockApi.delete.mockResolvedValue({});
    mockGets({
      plugins: [plugin({ display_name: "Sodium" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByText("Remove"));
    await waitFor(() => {
      expect(screen.getByText("Remove Sodium?")).toBeInTheDocument();
    });
    expect(mockApi.delete).not.toHaveBeenCalled();
    // The dialog's confirm button has no `.sm` class; the row's "Remove" button
    // has.
    const confirmBtn = screen
      .getAllByText("Remove")
      .find(
        (el) =>
          el.tagName === "BUTTON" &&
          el.classList.contains("danger") &&
          !el.classList.contains("sm"),
      );
    if (!confirmBtn) throw new Error("confirm button not found");
    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        expect.stringContaining("/plugins/p1"),
      );
    });
  });
});

describe("ServerPluginsTab dependencies toggle active state (#1357)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("marks the Dependencies button active and expanded while its panel is open", async () => {
    mockGets({
      plugins: [plugin({ source: "modrinth" })],
      validation: EMPTY_VALIDATION,
    });
    mockApi.get.mockImplementation((url: string) => {
      if (url.includes("/dependencies")) {
        return Promise.resolve({ dependencies: [] });
      }
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({
          plugins: [plugin({ source: "modrinth" })],
        });
      }
      return Promise.resolve({});
    });
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    const depsBtn = screen.getByText("Dependencies", { selector: "button" });
    expect(depsBtn.classList.contains("active")).toBe(false);
    expect(depsBtn).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(depsBtn);
    expect(depsBtn.classList.contains("active")).toBe(true);
    expect(depsBtn).toHaveAttribute("aria-expanded", "true");
  });
});

describe("ServerPluginsTab Dependencies list", () => {
  it.each([
    ["required", true, "required installed", "running"],
    ["required", false, "required missing", "crashed"],
    ["incompatible", true, "incompatible installed", "crashed"],
    ["incompatible", false, "incompatible not installed", "stopped"],
    ["embedded", false, "included ", null],
  ])(
    "shows a dependency of type %s, installed: %s",
    async (type, installed, text, pill) => {
      mockGets({ plugins: [], validation: EMPTY_VALIDATION });
      mockApi.get.mockImplementation((url: string) =>
        Promise.resolve(
          url.includes("/dependencies")
            ? {
                dependencies: [
                  {
                    project_id: "P",
                    version_id: null,
                    dependency_type: type,
                    project_title: "Other mod",
                    project_slug: "other",
                    installed,
                  },
                ],
              }
            : url.endsWith("/plugins/validate")
              ? EMPTY_VALIDATION
              : url.endsWith("/plugins/updates")
                ? { updates: [] }
                : { plugins: [plugin({ source: "modrinth" })] },
        ),
      );
      renderTab();
      fireEvent.click(
        await screen.findByText("Dependencies", { selector: "button" }),
      );

      const row = (await screen.findByText("Other mod")).closest("li");
      expect(row?.textContent).toBe(`Other mod ${text}`);
      expect(row?.querySelector(".pill")?.className ?? null).toBe(
        pill && `pill ${pill}`,
      );
    },
  );
});

describe("ServerPluginsTab download button position (#1360)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders the download button inside the toolbar row", async () => {
    mockDownload.downloadFile.mockResolvedValue(undefined);
    mockGets({
      plugins: [plugin({ side: "client" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    const button = await screen.findByText("Download client modpack");
    expect(button.closest(".plugins-toolbar")).not.toBeNull();
  });
});

describe("ServerPluginsTab upload progress (issue #1419)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows a progress bar during JAR upload and hides it on success", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });

    let resolveUpload!: (value: unknown) => void;
    mockPostFormWithProgress.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveUpload = resolve;
        }),
    );
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });

    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    const file = new File(["x"], "test.jar", {
      type: "application/java-archive",
    });
    Object.defineProperty(file, "size", { value: 1024 });
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() => {
      expect(screen.getByRole("progressbar")).toBeInTheDocument();
    });

    resolveUpload({});

    await waitFor(() => {
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    });
  });

  it("hides the progress bar on upload error", async () => {
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    // Any rejection of the upload will do, so this is the API's answer to an
    // unhandled failure: a 500 `internal_error` (http_problem.py
    // INTERNAL_ERROR_REASON).
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    renderTab();
    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });

    const input = document.querySelector(
      'input[type="file"]',
    ) as HTMLInputElement;
    const file = new File(["x"], "test.jar", {
      type: "application/java-archive",
    });
    Object.defineProperty(file, "size", { value: 1024 });
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() => {
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    });
  });

  // Once its body is sent the API installs the jar even if the client goes, so
  // an abort would only hide the plugin.
  it("offers Cancel while the body uploads, not once it is all sent (#5009)", async () => {
    resetUploadProgress();
    mockGets({ plugins: [plugin()], validation: EMPTY_VALIDATION });
    let onProgress: (loaded: number, total: number) => void = () => {};
    mockPostFormWithProgress.mockImplementation((_path, _form, progress) => {
      onProgress = progress;
      return new Promise(() => {});
    });
    renderTab();
    await screen.findByText("Sodium");
    fireEvent.change(
      document.querySelector('input[type="file"]') as HTMLInputElement,
      { target: { files: [new File(["x"], "test.jar")] } },
    );
    await waitFor(() => expect(mockPostFormWithProgress).toHaveBeenCalled());
    const cancel = () =>
      screen.queryByRole("button", { name: t("common.cancel") });

    act(() => onProgress(999, 1000));
    expect(cancel()).toBeInTheDocument();

    act(() => onProgress(1000, 1000));
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
    expect(cancel()).toBeNull();

    resetUploadProgress();
  });
});

describe("ServerPluginsTab Bedrock discovery hint (issue #1543)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const HINT_TEXT =
    "Bedrock players also need Floodgate. Install Floodgate-Spigot in one click from the plugin catalog, or download its jar from the";
  const HINT_LINK = "GeyserMC download page";

  // A real Geyser-Spigot install: mixed-case manifest identifier and a null
  // Modrinth project id. The gate must normalize case to detect it.
  const geyserByManifest = plugin({
    display_name: "Geyser-Spigot",
    mod_identifier: "Geyser-Spigot",
    source_project_id: null,
  });

  function renderTabFor(
    serverType: string,
    bedrockEnabled: boolean,
    plugins: unknown[] = [],
  ) {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    mockApi.get.mockImplementation((url: string) => {
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins });
      }
      if (url === "/api/meta") {
        // The API derives `bedrock_enabled` as `relay_enabled AND
        // relay.bedrock_enabled` (core/api/meta.py), so `relay_enabled: true`
        // is the one relay state legal for both values of `bedrockEnabled`.
        // Pinning it keeps the fixture from also asserting "the relay is off"
        // in the false case, which these tests are not about.
        return Promise.resolve(
          meta({ relay_enabled: true, bedrock_enabled: bedrockEnabled }),
        );
      }
      return Promise.resolve({});
    });
    return render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ToastProvider>
            <ServerPluginsTab
              server={server({ server_type: serverType })}
              communityId={CID}
              can={allow}
            />
          </ToastProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
  }

  it("shows the hint when Geyser is detected by its mixed-case manifest", async () => {
    renderTabFor("paper", true, [geyserByManifest]);

    expect(await screen.findByText(HINT_TEXT)).toBeInTheDocument();
    const link = screen.getByRole("link", { name: HINT_LINK });
    expect(link).toHaveAttribute(
      "href",
      "https://geysermc.org/download#floodgate",
    );
  });

  it.each(["wKkoqHrH", "geyser"])(
    "shows the hint when Geyser is a Modrinth catalog install (%s)",
    async (projectId) => {
      renderTabFor("paper", true, [
        plugin({
          display_name: "Geyser",
          mod_identifier: null,
          source_project_id: projectId,
        }),
      ]);

      expect(await screen.findByText(HINT_TEXT)).toBeInTheDocument();
    },
  );

  it("hides the hint when paper + flag on but no Geyser plugin is installed", async () => {
    renderTabFor("paper", true, [plugin()]);

    await waitFor(() => {
      expect(screen.getByText("Sodium")).toBeInTheDocument();
    });
    expect(screen.queryByText(HINT_TEXT)).not.toBeInTheDocument();
  });

  it("hides the hint when the deployment flag is off, even with Geyser", async () => {
    renderTabFor("paper", false, [geyserByManifest]);

    await waitFor(() => {
      expect(screen.getByText("Geyser-Spigot")).toBeInTheDocument();
    });
    expect(screen.queryByText(HINT_TEXT)).not.toBeInTheDocument();
  });

  it("hides the hint for a non-paper server even when the flag is on", async () => {
    renderTabFor("fabric", true, [geyserByManifest]);

    await waitFor(() => {
      expect(screen.getByText("Geyser-Spigot")).toBeInTheDocument();
    });
    expect(screen.queryByText(HINT_TEXT)).not.toBeInTheDocument();
  });
});

describe("ServerPluginsTab Source column (issue #1934)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("labels a GeyserMC catalog install with its catalog, not 'Local'", async () => {
    mockGets({
      plugins: [
        plugin({
          display_name: "Floodgate-Spigot",
          source: "geyser",
          source_project_id: "floodgate",
        }),
      ],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    await screen.findByText("Floodgate-Spigot");

    expect(screen.getByText("GeyserMC")).toBeInTheDocument();
    expect(screen.queryByText("Local")).not.toBeInTheDocument();
  });

  it("labels a manual upload 'Local'", async () => {
    mockGets({
      plugins: [plugin({ source: "local" })],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    await screen.findByText("Sodium");

    expect(screen.getByText("Local")).toBeInTheDocument();
  });

  it("labels a provenance-unknown row 'Unknown', not 'Local' (issue #2059)", async () => {
    mockGets({
      plugins: [
        plugin({
          display_name: "Restored Mod",
          source: "unknown",
          source_project_id: null,
        }),
      ],
      validation: EMPTY_VALIDATION,
    });
    renderTab();
    await screen.findByText("Restored Mod");

    expect(screen.getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("Local")).not.toBeInTheDocument();
  });
});

describe("ServerPluginsTab a dialog left while its request is out", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const PLAN = {
    entries: [
      {
        dep_identifier: "fabric-api",
        required_range: ">=0.90.0",
        status: "needs_import",
        will_import: {
          project_id: "P_FABRICAPI",
          version_id: "V1",
          slug: "fabric-api",
          version_number: "0.92.0",
        },
        depth: 0,
        required_by: null,
        blocked: false,
      },
    ],
    validation: EMPTY_VALIDATION,
  };

  function routeGets() {
    mockApi.get.mockImplementation((url: string) => {
      if (url.includes("/catalog/projects/")) {
        return Promise.resolve({
          project: {
            project_id: "PROJ1",
            slug: "sodium",
            title: "Sodium",
            description: "Rendering engine",
            author: "CaffeineMC",
            downloads: 50000,
            icon_url: null,
            categories: [],
            game_versions: ["1.21"],
            loaders: ["fabric"],
            body: "",
          },
          versions: [
            {
              version_id: "V1",
              version_number: "0.5.0",
              name: "Sodium 0.5.0",
              game_versions: ["1.21"],
              date_published: "2026-06-20T00:00:00Z",
              dependencies: [],
              files: [],
              loaders: ["fabric"],
            },
          ],
        });
      }
      if (url.includes("/catalog/search")) {
        return Promise.resolve({
          hits: [
            {
              project_id: "PROJ1",
              slug: "sodium",
              title: "Sodium",
              description: "Rendering engine",
              author: "CaffeineMC",
              downloads: 50000,
              icon_url: null,
              categories: [],
              latest_game_versions: ["1.21"],
            },
          ],
          limit: 20,
          offset: 0,
          total_hits: 1,
        });
      }
      if (url.endsWith("/plugins/validate")) {
        return Promise.resolve(EMPTY_VALIDATION);
      }
      if (url.endsWith("/plugins/updates")) {
        return Promise.resolve({ updates: [] });
      }
      if (url.endsWith("/plugins")) {
        return Promise.resolve({ plugins: [] });
      }
      return Promise.resolve({});
    });
  }

  const listReads = () =>
    mockApi.get.mock.calls.filter(([url]) => String(url).endsWith("/plugins"))
      .length;

  it.each(["back", "escape"] as const)(
    "leaves the browser opened next, and its search, as they were at an install left by %s",
    async (leave) => {
      routeGets();
      let answer = () => {};
      mockApi.post.mockReturnValue(
        new Promise((resolve) => {
          answer = () => resolve(plugin());
        }),
      );
      renderTab();
      const browse = await screen.findByRole("button", {
        name: t("plugins.browse"),
      });
      const search = () =>
        screen.getByPlaceholderText(t("plugins.search.placeholder"));
      fireEvent.click(browse);
      fireEvent.change(search(), { target: { value: "sodium" } });
      fireEvent.click(
        (await screen.findByText("Rendering engine")).closest(
          "button",
        ) as HTMLElement,
      );
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("plugins.search.install"),
        }),
      );
      await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
      if (leave === "back") {
        fireEvent.click(
          screen.getByRole("button", { name: t("plugins.search.back") }),
        );
      } else {
        fireEvent.keyDown(document, { key: "Escape" });
        fireEvent.click(browse);
      }
      fireEvent.change(search(), { target: { value: "lithium" } });
      const reads = listReads();

      await act(async () => answer());
      expect(
        await screen.findByText(
          t("plugins.catalogInstalled").replace(
            "{Noun}",
            t("plugins.contentNoun.singularCap.mods"),
          ),
        ),
      ).toBeInTheDocument();
      await waitFor(() => expect(listReads()).toBeGreaterThan(reads));
      expect(search()).toHaveValue("lithium");
    },
  );

  it("leaves the resolve dialog opened next as it was at the answer to an apply left by Escape", async () => {
    routeGets();
    let answer = () => {};
    mockApi.post.mockImplementation((url: string) =>
      url.endsWith("/plugins/resolve/apply")
        ? new Promise((resolve) => {
            answer = () => resolve({ plan: PLAN, installed: [], failed: [] });
          })
        : Promise.resolve(PLAN),
    );
    renderTab();
    const resolve = await screen.findByRole("button", {
      name: t("plugins.resolve.action"),
    });
    fireEvent.click(resolve);
    fireEvent.click(
      await screen.findByRole("button", { name: t("plugins.resolve.apply") }),
    );
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        expect.stringContaining("/plugins/resolve/apply"),
      ),
    );
    fireEvent.keyDown(document, { key: "Escape" });
    fireEvent.click(resolve);
    await screen.findByRole("button", { name: t("plugins.resolve.apply") });
    const reads = listReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("plugins.resolve.applied")),
    ).toBeInTheDocument();
    await waitFor(() => expect(listReads()).toBeGreaterThan(reads));
    expect(
      screen.getByRole("dialog", { name: t("plugins.resolve.title") }),
    ).toBeInTheDocument();
  });
});
