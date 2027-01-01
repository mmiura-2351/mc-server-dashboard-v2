import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  MemoryRouter,
  type NavigateFunction,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { ToastProvider } from "../components/Toast.tsx";
import {
  _resetForTesting as resetUploadProgress,
  startUpload,
  useUploadProgress,
} from "../components/useUploadProgress.ts";
import { en } from "../i18n/en.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import { capabilitiesKey } from "../permissions/capabilities.ts";
import { meta } from "../test/meta.ts";
import { ServerCreatePage } from "./ServerCreatePage.tsx";

const CID = "c1";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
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

let mockCanCreate = true;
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
  usePermissions: () => ({ status: "loaded", can: () => mockCanCreate }),
}));

// Route api.get by path so the wizard's parallel catalog/version/port reads each
// resolve to their endpoint's shape.
function defaultGet(path: string) {
  if (path === "/api/versions") {
    return Promise.resolve({ server_types: ["vanilla", "paper", "fabric"] });
  }
  if (path.startsWith("/api/versions/")) {
    return Promise.resolve({ versions: ["1.21.6", "1.21.5"] });
  }
  if (path.startsWith("/api/ports/check/")) {
    return Promise.resolve({ port: 25565, in_range: true, available: true });
  }
  if (path === "/api/ports/available") {
    return Promise.resolve({ ports: [25570] });
  }
  if (path === "/api/meta") {
    // Default to direct mode (relay off): the port control stays visible. The
    // memory knobs come back `null` — the page reads them defensively, so
    // omitting them would be indistinguishable from an unconfigured operator
    // and would leave the memory-limit tests passing for the wrong reason.
    return Promise.resolve(meta());
  }
  return Promise.reject(new Error(`unexpected GET ${path}`));
}

// A location probe mirrors the current path so tests can assert the
// post-create redirect (the URL the page navigates to).
let lastPath = "";
let go: NavigateFunction;
function LocationProbe() {
  const loc = useLocation();
  lastPath = loc.pathname;
  go = useNavigate();
  return null;
}

// The page creates in the community named by the URL `:cid`, so mount it under
// a matching route. Default to the member community; pass another cid to
// exercise the not-found state for a community outside the caller's membership.
function renderPage(path = `/communities/${CID}/servers/new`) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <MemoryRouter initialEntries={[path]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <LocationProbe />
          <Routes>
            <Route
              path="/communities/:cid/servers/new"
              element={<ServerCreatePage />}
            />
          </Routes>
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { ...result, queryClient };
}

function activeTab(): string | null {
  return (
    screen
      .getAllByRole("tab")
      .find((el) => el.getAttribute("aria-selected") === "true")?.textContent ??
    null
  );
}

// Pick the Paper type and wait for its versions to load — until then Next stays
// disabled and a click on it is a no-op, which races the rest of the walk under
// full-suite timing.
async function pickTypeAndVersion() {
  fireEvent.click(await screen.findByText(t("serverCreate.type.paper")));
  await waitFor(() =>
    expect(screen.getByText(t("serverCreate.next"))).toBeEnabled(),
  );
}

// Walk steps 1→2 leaving a create-ready form: pick a type, the latest version
// preselects, advance to config, and fill the name.
async function reachConfigStep(name = "survival") {
  await pickTypeAndVersion();
  fireEvent.click(screen.getByText(t("serverCreate.next")));
  const nameInput = await screen.findByLabelText(t("serverCreate.nameLabel"));
  fireEvent.change(nameInput, { target: { value: name } });
}

beforeEach(() => {
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockPostFormWithProgress.mockReset();
  lastPath = "";
  mockCanCreate = true;
  mockApi.get.mockImplementation(defaultGet);
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("ServerCreatePage gating", () => {
  it("gates the whole page on server:create", () => {
    mockCanCreate = false;
    renderPage();
    expect(screen.getByText(t("serverCreate.denied"))).toBeInTheDocument();
    expect(screen.queryByText(t("serverCreate.typeHeading"))).toBeNull();
  });

  it("shows the not-found state for a URL cid outside the membership list (#784)", () => {
    renderPage("/communities/other/servers/new");
    expect(screen.getByText(t("community.notFound.title"))).toBeInTheDocument();
    // It must not render the wizard for a community the caller is not in.
    expect(screen.queryByText(t("serverCreate.typeHeading"))).toBeNull();
  });
});

describe("Step 1 — type & version", () => {
  it("preselects the latest version after picking a type", async () => {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.type.paper")));
    expect(await screen.findByDisplayValue("1.21.6")).toBeInTheDocument();
  });

  it("blocks Next until a type and version are chosen", async () => {
    renderPage();
    await screen.findByText(t("serverCreate.type.paper"));
    expect(screen.getByText(t("serverCreate.next"))).toBeDisabled();
    fireEvent.click(screen.getByText(t("serverCreate.type.paper")));
    // Next flips to enabled once the versions load.
    await waitFor(() =>
      expect(screen.getByText(t("serverCreate.next"))).toBeEnabled(),
    );
  });

  it("marks only the chosen type's card as pressed", async () => {
    renderPage();
    const paper = await screen.findByRole("button", {
      name: new RegExp(t("serverCreate.type.paper")),
    });
    expect(screen.queryByRole("button", { pressed: true })).toBeNull();

    fireEvent.click(paper);

    expect(screen.getAllByRole("button", { pressed: true })).toEqual([paper]);
  });

  it("changes nothing when the selected type is clicked again", async () => {
    renderPage();
    await pickTypeAndVersion();
    const select = screen.getByLabelText(t("serverCreate.versionLabel"));
    fireEvent.change(select, { target: { value: "1.21.5" } });

    fireEvent.click(screen.getByText(t("serverCreate.type.paper")));

    expect(select).toHaveValue("1.21.5");
    expect(screen.getByText(t("serverCreate.next"))).toBeEnabled();
  });

  it("creates with the version the select shows, however often the type is clicked", async () => {
    let answerVersions = (_: { versions: string[] }) => {};
    mockApi.get.mockImplementation((path: string) =>
      path.startsWith("/api/versions/")
        ? new Promise((resolve) => {
            answerVersions = resolve;
          })
        : defaultGet(path),
    );
    mockApi.post.mockResolvedValue({ id: "s1" });
    renderPage();

    // A double-click before the versions load.
    const paper = await screen.findByText(t("serverCreate.type.paper"));
    fireEvent.click(paper);
    fireEvent.click(paper);
    await screen.findByText(t("serverCreate.versionLoading"));
    answerVersions({ versions: ["1.21.6", "1.21.5"] });
    await waitFor(() =>
      expect(screen.getByText(t("serverCreate.next"))).toBeEnabled(),
    );

    // Another click once they are loaded, back from step 2.
    fireEvent.click(screen.getByText(t("serverCreate.next")));
    fireEvent.click(await screen.findByText(t("serverCreate.back")));
    fireEvent.click(screen.getByText(t("serverCreate.type.paper")));
    expect(screen.getByLabelText(t("serverCreate.versionLabel"))).toHaveValue(
      "1.21.6",
    );
    fireEvent.click(screen.getByText(t("serverCreate.next")));

    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.nameLabel")),
      { target: { value: "survival" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.mc_version).toBe("1.21.6");
  });

  it.each([
    { pick: undefined, sent: "1.21.6", after: ["1.21.9", "1.21.6", "1.21.5"] },
    { pick: "1.21.5", sent: "1.21.5", after: ["1.21.6"] },
  ])(
    "creates with $sent, shown on step 1, when the list changes on step 2 (#5477)",
    async ({ pick, sent, after }) => {
      mockApi.post.mockResolvedValue({ id: "new-id" });
      const { queryClient } = renderPage();
      await pickTypeAndVersion();
      if (pick !== undefined) {
        fireEvent.change(
          screen.getByLabelText(t("serverCreate.versionLabel")),
          {
            target: { value: pick },
          },
        );
      }
      fireEvent.click(
        screen.getByRole("button", { name: t("serverCreate.next") }),
      );
      fireEvent.change(screen.getByLabelText(t("serverCreate.nameLabel")), {
        target: { value: "survival" },
      });

      await act(async () => {
        queryClient.setQueryData(["versions", "paper"], { versions: after });
        await new Promise((resolve) => setTimeout(resolve, 5));
      });
      fireEvent.click(
        screen.getByRole("button", { name: t("serverCreate.create") }),
      );

      await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
      const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
      expect(body).toMatchObject({ server_type: "paper", mc_version: sent });
    },
  );

  it("shows a NeoForge card when the catalog lists neoforge (#4986)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/versions") {
        return Promise.resolve({ server_types: ["forge", "neoforge"] });
      }
      return defaultGet(path);
    });
    renderPage();

    expect(await screen.findByText("NeoForge")).toBeInTheDocument();
    expect(
      screen.getByText(t("serverCreate.typeSub.neoforge")),
    ).toBeInTheDocument();
    expect(screen.queryByText("neoforge")).toBeNull();
  });

  it("falls back to the raw type string for a catalog type not in TYPE_LABEL (#791)", async () => {
    // A future catalog type unknown to the hardcoded TYPE_LABEL map must not
    // render a blank card — it must show the raw type string instead.
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/versions") {
        return Promise.resolve({
          server_types: ["vanilla", "paper", "future_engine"],
        });
      }
      return defaultGet(path);
    });
    renderPage();

    // Known types still show their translated labels.
    expect(
      await screen.findByText(t("serverCreate.type.vanilla")),
    ).toBeInTheDocument();
    // The unmapped type falls back to its raw string — the card is not blank.
    expect(screen.getByText("future_engine")).toBeInTheDocument();
  });
});

describe("Step 2 — port check", () => {
  it("auto-suggests the game port from /ports/available on entering step 2", async () => {
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));

    expect(await screen.findByDisplayValue("25570")).toBeInTheDocument();
    expect(mockApi.get).toHaveBeenCalledWith("/api/ports/available");
  });

  it("does not clobber a user-typed port with the suggestion", async () => {
    // Block the suggest until after the user types, then let it resolve: the
    // user's value must win.
    let resolveAvailable: (v: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/ports/available") {
        return new Promise((resolve) => {
          resolveAvailable = resolve;
        });
      }
      return defaultGet(path);
    });
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));

    const portInput = await screen.findByLabelText(t("serverCreate.portLabel"));
    fireEvent.change(portInput, { target: { value: "30000" } });
    resolveAvailable({ ports: [25570] });

    await waitFor(() =>
      expect(screen.getByLabelText(t("serverCreate.portLabel"))).toHaveValue(
        30000,
      ),
    );
  });

  it("reports an available port on blur", async () => {
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));

    const portInput = await screen.findByLabelText(t("serverCreate.portLabel"));
    fireEvent.change(portInput, { target: { value: "25565" } });
    fireEvent.blur(portInput);

    expect(
      await screen.findByText(t("serverCreate.portAvailable")),
    ).toBeInTheDocument();
  });

  it("flags a taken port on blur", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path.startsWith("/api/ports/check/")) {
        return Promise.resolve({ in_range: true, available: false });
      }
      return defaultGet(path);
    });
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));

    const portInput = await screen.findByLabelText(t("serverCreate.portLabel"));
    fireEvent.change(portInput, { target: { value: "25565" } });
    fireEvent.blur(portInput);

    expect(
      await screen.findByText(t("serverCreate.portTaken")),
    ).toBeInTheDocument();
  });

  it("ignores a stale out-of-order port-check response (#1592)", async () => {
    // Two blurs in quick succession on different ports: the first port's check
    // resolves *after* the second's. Without a request guard the stale "taken"
    // verdict for 25565 would clobber the current "available" verdict for 25566.
    let resolveFirst: (v: unknown) => void = () => {};
    let resolveSecond: (v: unknown) => void = () => {};
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/ports/check/25565") {
        return new Promise((resolve) => {
          resolveFirst = resolve;
        });
      }
      if (path === "/api/ports/check/25566") {
        return new Promise((resolve) => {
          resolveSecond = resolve;
        });
      }
      return defaultGet(path);
    });
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));

    const portInput = await screen.findByLabelText(t("serverCreate.portLabel"));
    // First blur on 25565 leaves its check pending.
    fireEvent.change(portInput, { target: { value: "25565" } });
    fireEvent.blur(portInput);
    // Second blur on 25566 supersedes it.
    fireEvent.change(portInput, { target: { value: "25566" } });
    fireEvent.blur(portInput);

    // The current (second) request resolves first: available.
    resolveSecond({ in_range: true, available: true });
    expect(
      await screen.findByText(t("serverCreate.portAvailable")),
    ).toBeInTheDocument();

    // The stale (first) request resolves later as taken — it must be ignored.
    resolveFirst({ in_range: true, available: false });
    await waitFor(() =>
      expect(
        screen.getByText(t("serverCreate.portAvailable")),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText(t("serverCreate.portTaken"))).toBeNull();
  });
});

describe("Step 2 — port control gated on relay mode (#1002)", () => {
  function relayGet(path: string) {
    if (path === "/api/meta") {
      return Promise.resolve(meta({ relay_enabled: true }));
    }
    return defaultGet(path);
  }

  it("shows the port control in direct mode (relay off)", async () => {
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));
    expect(
      await screen.findByLabelText(t("serverCreate.portLabel")),
    ).toBeInTheDocument();
  });

  it("shows the port control while /api/meta is still loading (#1061)", async () => {
    // Stall meta so it never resolves during the test.
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/meta") {
        return new Promise(() => {});
      }
      return defaultGet(path);
    });
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));
    expect(
      await screen.findByLabelText(t("serverCreate.portLabel")),
    ).toBeInTheDocument();
  });

  it("shows the port control when /api/meta fails (#1061)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/meta") {
        return Promise.reject(new Error("network error"));
      }
      return defaultGet(path);
    });
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));
    // Wait for step 2 to render, then confirm port is visible.
    await waitFor(() =>
      expect(
        screen.getByLabelText(t("serverCreate.portLabel")),
      ).toBeInTheDocument(),
    );
  });

  it("hides the port control in relay mode and never queries /ports/available", async () => {
    mockApi.get.mockImplementation(relayGet);
    renderPage();
    await pickTypeAndVersion();
    fireEvent.click(screen.getByText(t("serverCreate.next")));
    // Advancing to config resolves; in relay mode the port field is hidden.
    await waitFor(() =>
      expect(screen.queryByLabelText(t("serverCreate.portLabel"))).toBeNull(),
    );
    expect(mockApi.get).not.toHaveBeenCalledWith("/api/ports/available");
  });

  it("omits game_port from the create body in relay mode", async () => {
    mockApi.get.mockImplementation(relayGet);
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.game_port).toBeUndefined();
  });
});

describe("Step 2 — config & EULA", () => {
  it("warns when the EULA is not accepted", async () => {
    renderPage();
    await reachConfigStep();
    expect(screen.getByText(t("serverCreate.eulaWarning"))).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(t("serverCreate.eulaLabel")));
    expect(screen.queryByText(t("serverCreate.eulaWarning"))).toBeNull();
  });

  it("creates and navigates to the new server detail route", async () => {
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.click(screen.getByLabelText(t("serverCreate.eulaLabel")));
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-new`);
    });
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body).toMatchObject({
      name: "survival",
      mc_edition: "java",
      mc_version: "1.21.6",
      server_type: "paper",
      accept_eula: true,
    });
  });

  it("sends server.properties overrides as config", async () => {
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.click(screen.getByText(t("serverCreate.propAdd")));
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.propKeyPlaceholder")),
      {
        target: { value: "difficulty" },
      },
    );
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.propValuePlaceholder")),
      { target: { value: "hard" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.config).toEqual({ difficulty: "hard" });
  });

  it("writes the motd override from the MOTD editor (#1655)", async () => {
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.click(screen.getByRole("button", { name: t("motd.add") }));
    // The row's key is motd, and its value is edited in the MOTD editor.
    expect(
      screen.getByLabelText(t("serverCreate.propKeyPlaceholder")),
    ).toHaveValue("motd");
    expect(
      screen.queryByLabelText(t("serverCreate.propValuePlaceholder")),
    ).toBeNull();
    const box = screen.getByRole("textbox", {
      name: t("motd.label"),
    }) as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "Sakura SMP\nsurvival" } });
    box.setSelectionRange(0, 10);
    fireEvent.select(box);
    fireEvent.click(screen.getByRole("button", { name: t("motd.color.gold") }));
    // The preview shows it under the name, as the server list will.
    const preview = screen.getByRole("figure", { name: t("motd.preview") });
    expect(preview).toHaveTextContent("survivalSakura SMPsurvival");
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.config).toEqual({ motd: "§6Sakura SMP§r\nsurvival" });
  });
});

describe("Step 2 — resource allocation (#715)", () => {
  it("includes set memory limit and CPU allocation in the create config", async () => {
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.memoryLimitLabel")),
      { target: { value: "2048" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.cpuAllocationLabel")),
      { target: { value: "2000" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.config).toEqual({ memory_limit_mb: 2048, cpu_millis: 2000 });
  });

  it("omits blank resource fields from the create config", async () => {
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.config).toEqual({});
  });

  it("prefills the memory limit with the operator default from /meta (#1069)", async () => {
    // The sibling knob to max_memory_limit_mb: when the operator configures a
    // default, the untouched field seeds from it rather than staying blank.
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/meta") {
        return Promise.resolve(meta({ default_memory_limit_mb: 2048 }));
      }
      return defaultGet(path);
    });
    renderPage();
    await reachConfigStep();
    const input = (await screen.findByLabelText(
      t("serverCreate.memoryLimitLabel"),
    )) as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe("2048"));
  });

  it("blocks submit on a memory limit below the floor", async () => {
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.memoryLimitLabel")),
      { target: { value: "256" } },
    );
    expect(
      screen.getByText(t("serverDetail.settings.memoryLimitRangeNoLimit")),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });

  it("blocks submit on a memory limit above the ceiling", async () => {
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.memoryLimitLabel")),
      { target: { value: "1048577" } },
    );
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });

  it("blocks submit above the operator-configured ceiling that the default would allow (#1069)", async () => {
    // With a configured max of 4096 MiB, 8192 is out of range even though it
    // sits well under the default 1 TiB ceiling — so this reddens only if the
    // page honours the /meta ceiling rather than the hardcoded default.
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/meta") {
        return Promise.resolve(meta({ max_memory_limit_mb: 4096 }));
      }
      return defaultGet(path);
    });
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.memoryLimitLabel")),
      { target: { value: "8192" } },
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("serverCreate.create") }),
      ).toBeDisabled(),
    );
    expect(
      screen.getByText(
        t("serverDetail.settings.memoryLimitRangeMax", { max: 4096 }),
      ),
    ).toBeInTheDocument();
  });

  it("names the operator's maximum beside a default, too (#5675)", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/meta") {
        return Promise.resolve(
          meta({ default_memory_limit_mb: 2048, max_memory_limit_mb: 4096 }),
        );
      }
      return defaultGet(path);
    });
    renderPage();
    await reachConfigStep();
    const field = screen.getByLabelText(t("serverCreate.memoryLimitLabel"));
    await waitFor(() => expect(field).toHaveValue(2048));
    fireEvent.change(field, { target: { value: "8192" } });
    expect(screen.getByText(/leave blank for the default/)).toHaveTextContent(
      "between 512 and 4096 MiB",
    );
  });

  // A blank field takes the operator default at create when one is set, else
  // runs under the operator max, else with no limit. The placeholder and hint
  // say which.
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
      placeholder: t("serverCreate.memoryLimitDefault"),
      hint: t("serverCreate.memoryLimitHint"),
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
      placeholder: t("serverCreate.memoryLimitDefault"),
      hint: t("serverCreate.memoryLimitHint"),
    },
  ])(
    "says what a blank limit does with $setting (#4772)",
    async ({ metaOverrides, placeholder, hint }) => {
      mockApi.get.mockImplementation((path: string) => {
        if (path === "/api/meta") {
          return Promise.resolve(meta(metaOverrides));
        }
        return defaultGet(path);
      });
      renderPage();
      await reachConfigStep();
      expect(await screen.findByText(hint)).toBeInTheDocument();
      expect(
        screen.getByLabelText(t("serverCreate.memoryLimitLabel")),
      ).toHaveAttribute("placeholder", placeholder);
    },
  );

  it("blocks submit on a non-integer memory limit", async () => {
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.memoryLimitLabel")),
      { target: { value: "1024.5" } },
    );
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });

  it("blocks submit on a CPU allocation below the floor", async () => {
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.cpuAllocationLabel")),
      { target: { value: "50" } },
    );
    expect(
      screen.getByText(t("serverCreate.cpuAllocationRange")),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });

  it("blocks submit on a CPU allocation above the ceiling", async () => {
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.cpuAllocationLabel")),
      { target: { value: "128001" } },
    );
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });

  it("blocks submit on a non-integer CPU allocation", async () => {
    renderPage();
    await reachConfigStep();
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.cpuAllocationLabel")),
      { target: { value: "100.5" } },
    );
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });
});

describe("create error surfacing", () => {
  // The reason → message table lives in serverCreateErrorPresentation.test.ts;
  // these pin how the wizard places each presentation.
  it("toasts a mapped failure and keeps the form for a retry", async () => {
    mockApi.post.mockRejectedValue(new ApiError(409, { reason: "port_taken" }));
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    expect(
      (await screen.findByText(t("serverCreate.error.port_taken"))).closest(
        ".toast",
      ),
    ).not.toBeNull();
    expect(screen.queryByText(t("serverCreate.genericError"))).toBeNull();
    expect(lastPath).toBe(`/communities/${CID}/servers/new`);
    // Still on the config step with the typed name, and submittable again.
    expect(screen.getByLabelText(t("serverCreate.nameLabel"))).toHaveValue(
      "survival",
    );
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeEnabled();
  });

  it("shows a name-field reason inline on the name field", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(422, { reason: "invalid_server_name" }),
    );
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      t("serverCreate.error.invalid_server_name"),
    );
    expect(alert.closest(".field")).toContainElement(
      screen.getByLabelText(t("serverCreate.nameLabel")),
    );
    expect(document.querySelector(".toast")).toBeNull();
  });

  // The row committed but its creation did not finish: the server exists, so
  // the wizard says so and opens it, where it can be deleted.
  it("opens a server created incomplete and names the remedy (503 seed_failed)", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(503, { reason: "seed_failed", server_id: "s-partial" }),
    );
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    const message = t("serverCreate.error.seed_failed");
    expect((await screen.findByText(message)).closest(".toast")).not.toBeNull();
    expect(message).toMatch(/^The server was created, but/);
    expect(message).toMatch(/Delete it and create it again\.$/);
    expect(screen.queryByText(t("serverCreate.genericError"))).toBeNull();
    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-partial`);
    });
  });

  it("maps a structural validation_error on name to the field", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(422, {
        reason: "validation_error",
        errors: [
          {
            loc: ["body", "name"],
            msg: "String too short",
            type: "string_too_short",
          },
        ],
      }),
    );
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    expect(
      await screen.findByText(t("common.fieldError.tooShort")),
    ).toBeInTheDocument();
  });

  // A port the schema bounds refuse lands on the port field.
  it("maps a structural validation_error on game_port to the port field", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(422, {
        reason: "validation_error",
        errors: [
          {
            loc: ["body", "game_port"],
            msg: "Input should be less than or equal to 65535",
            type: "less_than_equal",
          },
        ],
      }),
    );
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    const alert = await screen.findByText(t("common.fieldError.tooLarge"));
    expect(alert.closest(".field")).toContainElement(
      screen.getByLabelText(t("serverCreate.portLabel")),
    );
    expect(document.querySelector(".toast")).toBeNull();
  });
});

describe("Step 2 — server name length (#3915)", () => {
  // The API takes a name of at most 100 characters, counted as code points, so
  // an emoji counts once (an input's maxLength would count it twice).
  it("blocks submit on a name over 100 characters", async () => {
    renderPage();
    await reachConfigStep("\u{1F600}".repeat(100));
    const create = screen.getByRole("button", {
      name: t("serverCreate.create"),
    });
    const tooLong = t("serverCreate.nameTooLong", { max: 100 });
    expect(create).toBeEnabled();
    expect(screen.queryByText(tooLong)).toBeNull();

    fireEvent.change(screen.getByLabelText(t("serverCreate.nameLabel")), {
      target: { value: "a".repeat(101) },
    });
    expect(screen.getByText(tooLong)).toBeInTheDocument();
    expect(create).toBeDisabled();
    fireEvent.click(create);
    expect(mockApi.post).not.toHaveBeenCalled();
  });

  // An earlier refusal of the name must not hide why Create is held.
  it("shows the length message over an earlier server error", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(422, { reason: "invalid_server_name" }),
    );
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      t("serverCreate.error.invalid_server_name"),
    );

    fireEvent.change(screen.getByLabelText(t("serverCreate.nameLabel")), {
      target: { value: "a".repeat(101) },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      t("serverCreate.nameTooLong", { max: 100 }),
    );
  });
});

describe("Step 2 — join address name (slug) field (issue #981, gated on relay #1006)", () => {
  // The slug field is only shown when relay is enabled.
  function relayGet(path: string) {
    if (path === "/api/meta") {
      return Promise.resolve(meta({ relay_enabled: true }));
    }
    return defaultGet(path);
  }

  it("renders the optional slug field on step 2 in relay mode", async () => {
    mockApi.get.mockImplementation(relayGet);
    renderPage();
    await reachConfigStep();
    expect(
      screen.getByLabelText(t("serverCreate.slugLabel")),
    ).toBeInTheDocument();
    // Hint is shown when the field is blank (valid).
    expect(screen.getByText(t("serverCreate.slugHint"))).toBeInTheDocument();
  });

  it("hides the slug field in direct mode (relay off)", async () => {
    renderPage();
    await reachConfigStep();
    expect(screen.queryByLabelText(t("serverCreate.slugLabel"))).toBeNull();
  });

  it("sends the slug when explicitly set", async () => {
    mockApi.get.mockImplementation(relayGet);
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    fireEvent.change(screen.getByLabelText(t("serverCreate.slugLabel")), {
      target: { value: "myslug" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.slug).toBe("myslug");
  });

  it("omits slug from the body when the field is left blank", async () => {
    mockApi.get.mockImplementation(relayGet);
    mockApi.post.mockResolvedValue({ id: "s-new" });
    renderPage();
    await reachConfigStep();
    // Leave slug blank.
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(body.slug).toBeUndefined();
  });

  it("shows inline error for an invalid slug", async () => {
    mockApi.get.mockImplementation(relayGet);
    renderPage();
    await reachConfigStep();
    fireEvent.change(screen.getByLabelText(t("serverCreate.slugLabel")), {
      target: { value: "INVALID-UPPER" },
    });
    expect(screen.getByText(t("serverCreate.slugInvalid"))).toBeInTheDocument();
  });

  it("blocks submit while the slug is invalid", async () => {
    mockApi.get.mockImplementation(relayGet);
    renderPage();
    await reachConfigStep();
    fireEvent.change(screen.getByLabelText(t("serverCreate.slugLabel")), {
      target: { value: "-bad-start" },
    });
    expect(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    ).toBeDisabled();
  });

  it("surfaces 409 slug_taken inline on the slug field", async () => {
    mockApi.get.mockImplementation(relayGet);
    mockApi.post.mockRejectedValue(new ApiError(409, { reason: "slug_taken" }));
    renderPage();
    await reachConfigStep();
    fireEvent.change(screen.getByLabelText(t("serverCreate.slugLabel")), {
      target: { value: "taken" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(t("serverCreate.error.slug_taken"));
    const slugInput = screen.getByLabelText(t("serverCreate.slugLabel"));
    expect(alert.closest(".field")).toContainElement(slugInput);
    expect(slugInput).toHaveValue("taken");
    expect(lastPath).toBe(`/communities/${CID}/servers/new`);
  });

  it("clears the API slug error when the user edits the field", async () => {
    mockApi.get.mockImplementation(relayGet);
    mockApi.post.mockRejectedValue(new ApiError(409, { reason: "slug_taken" }));
    renderPage();
    await reachConfigStep();
    fireEvent.change(screen.getByLabelText(t("serverCreate.slugLabel")), {
      target: { value: "taken" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
    await screen.findByText(t("serverCreate.error.slug_taken"));

    // Editing the field clears the API error.
    fireEvent.change(screen.getByLabelText(t("serverCreate.slugLabel")), {
      target: { value: "different" },
    });
    expect(screen.queryByText(t("serverCreate.error.slug_taken"))).toBeNull();
  });
});

async function submitImport() {
  renderPage();
  fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
  fireEvent.change(await screen.findByLabelText(t("serverCreate.nameLabel")), {
    target: { value: "restored" },
  });
  const file = new File(["zip-bytes"], "export.zip", {
    type: "application/zip",
  });
  fireEvent.change(screen.getByLabelText(t("serverCreate.import.fileLabel")), {
    target: { files: [file] },
  });
  fireEvent.click(screen.getByText(t("serverCreate.import.submit")));
}

describe("import tab", () => {
  it("imports a ZIP and navigates to the new server", async () => {
    mockPostFormWithProgress.mockResolvedValue({ id: "s-imported" });
    await submitImport();

    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-imported`);
    });
    const form = mockPostFormWithProgress.mock.calls[0][1] as FormData;
    expect(form.get("name")).toBe("restored");
    expect(form.get("file")).toBeInstanceOf(File);
  });

  // An archive from elsewhere is given the type and version picked, and the
  // API detects the ones left to "Detect from the archive"; an export names its
  // own, and the API refuses the fields beside it.
  it("sends only the type and version picked for an archive from elsewhere, and neither for an export", async () => {
    // Each import is refused, so the form stays for the next.
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, { reason: "unrecognized_archive_layout" }),
    );
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.nameLabel")),
      { target: { value: "restored" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.import.fileLabel")),
      { target: { files: [new File(["zip"], "server.zip")] } },
    );
    const submit = screen.getByRole("button", {
      name: t("serverCreate.import.submit"),
    });

    const sent = async (count: number) => {
      await waitFor(() => {
        expect(mockPostFormWithProgress).toHaveBeenCalledTimes(count);
      });
      await waitFor(() => expect(submit).toBeEnabled());
      const form = mockPostFormWithProgress.mock.calls[
        count - 1
      ][1] as FormData;
      return [form.get("server_type"), form.get("mc_version")];
    };

    // Both start at "Detect from the archive", and neither is sent.
    fireEvent.click(
      screen.getByLabelText(t("serverCreate.import.sourceElsewhere")),
    );
    expect(
      await screen.findByRole("button", {
        name: new RegExp(t("serverCreate.import.detect")),
      }),
    ).toHaveClass("selected");
    fireEvent.click(submit);
    expect(await sent(1)).toEqual([null, null]);

    // A type picked is sent, its version still detected.
    fireEvent.click(await screen.findByText(t("serverCreate.type.paper")));
    const version = await screen.findByLabelText(
      t("serverCreate.versionLabel"),
    );
    expect(version).toHaveValue("");
    fireEvent.click(submit);
    expect(await sent(2)).toEqual(["paper", null]);

    // And a version picked too.
    fireEvent.change(version, { target: { value: "1.21.5" } });
    fireEvent.click(submit);
    expect(await sent(3)).toEqual(["paper", "1.21.5"]);

    // Back to an export, with both still picked: neither field is sent.
    fireEvent.click(
      screen.getByLabelText(t("serverCreate.import.sourceExport")),
    );
    fireEvent.click(submit);
    expect(await sent(4)).toEqual([null, null]);
  });

  // An export of a server that accepted the EULA holds its eula.txt, and the
  // import publishes it, so the first start passes the EULA check.
  it("says the source server's EULA acceptance carries over (#4828)", async () => {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));

    expect(
      await screen.findByText(/and EULA acceptance carry over\./),
    ).toBeInTheDocument();
    expect(screen.queryByText(/never carried over/)).toBeNull();
    expect(ja["serverCreate.import.lead"]).not.toContain("引き継がれません");
  });

  // The tab says what to upload in one lead and at most three facts as a list;
  // every other helper text sits under the field it concerns.
  it("shows one lead, one short list, and each other hint under its field", async () => {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
    const form = (
      await screen.findByText(t("serverCreate.import.heading"))
    ).closest("form") as HTMLFormElement;
    const fieldOf = (label: string) =>
      screen.getByLabelText(label).closest(".field");
    const expectLeadListAndFieldHints = () => {
      for (const hint of form.querySelectorAll(".hint")) {
        expect(hint.closest(".field"), hint.textContent ?? "").not.toBeNull();
      }
      expect(form.querySelectorAll("p")).toHaveLength(1);
      expect(form.querySelectorAll("ul").length).toBeLessThanOrEqual(1);
      expect(form.querySelectorAll("li").length).toBeLessThanOrEqual(3);
    };

    expectLeadListAndFieldHints();
    expect(fieldOf(t("serverCreate.nameLabel"))).toHaveTextContent(
      t("serverCreate.import.nameHint"),
    );
    expect(fieldOf(t("serverCreate.import.fileLabel"))).toHaveTextContent(
      t("serverCreate.import.fileHint"),
    );

    // An archive from elsewhere: detection is explained under the type and
    // version pickers, before the name field.
    fireEvent.click(
      screen.getByLabelText(t("serverCreate.import.sourceElsewhere")),
    );
    fireEvent.click(await screen.findByText(t("serverCreate.type.paper")));
    const version = await screen.findByLabelText(
      t("serverCreate.versionLabel"),
    );
    expectLeadListAndFieldHints();
    const detectHint = screen.getByText(t("serverCreate.import.detectHint"));
    expect(
      version.compareDocumentPosition(detectHint) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      detectHint.compareDocumentPosition(
        fieldOf(t("serverCreate.nameLabel")) as Element,
      ) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(fieldOf(t("serverCreate.import.fileLabel"))).toHaveTextContent(
      t("serverCreate.import.fileHintElsewhere"),
    );
  });

  // The jars of an archive from elsewhere are listed in the tab its server's
  // page has: Mods on a mod loader, Plugins on Paper, and either while the
  // type is left to detect (#6090).
  it("names the tab the server lists the archive's jars in (#6090)", async () => {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
    fireEvent.click(
      await screen.findByLabelText(t("serverCreate.import.sourceElsewhere")),
    );
    expect(
      await screen.findByText(
        "Jars in mods/ or plugins/ are listed in the Mods or Plugins tab.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByText(t("serverCreate.type.fabric")));
    expect(
      await screen.findByText(
        "Jars in mods/ or plugins/ are listed in the Mods tab.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByText(t("serverCreate.type.paper")));
    expect(
      await screen.findByText(
        "Jars in mods/ or plugins/ are listed in the Plugins tab.",
      ),
    ).toBeInTheDocument();
  });

  it("blocks the import of a name over 100 characters (#3915)", async () => {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.nameLabel")),
      { target: { value: "a".repeat(101) } },
    );
    expect(
      screen.getByText(t("serverCreate.nameTooLong", { max: 100 })),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: t("serverCreate.import.submit") }),
    ).toBeDisabled();
  });

  it("resets upload progress on successful import (#1984)", async () => {
    resetUploadProgress();
    mockPostFormWithProgress.mockResolvedValue({ id: "s-imported" });
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));

    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.nameLabel")),
      { target: { value: "restored" } },
    );
    const file = new File(["zip-bytes"], "export.zip", {
      type: "application/zip",
    });
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.import.fileLabel")),
      { target: { files: [file] } },
    );
    fireEvent.click(screen.getByText(t("serverCreate.import.submit")));

    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-imported`);
    });

    // The shared list of uploads must be empty after a successful import —
    // otherwise other upload surfaces show a stale progress bar.
    const { result } = renderHook(() => useUploadProgress());
    expect(result.current).toEqual([]);
  });

  it("shows the chosen filename after selecting a file", async () => {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
    expect(
      await screen.findByText(t("common.noFileChosen")),
    ).toBeInTheDocument();

    const file = new File(["zip-bytes"], "export.zip", {
      type: "application/zip",
    });
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.import.fileLabel")),
      {
        target: { files: [file] },
      },
    );

    expect(await screen.findByText("export.zip")).toBeInTheDocument();
    expect(screen.queryByText(t("common.noFileChosen"))).toBeNull();
  });

  async function submitImport() {
    renderPage();
    fireEvent.click(await screen.findByText(t("serverCreate.tab.import")));
    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.nameLabel")),
      { target: { value: "restored" } },
    );
    const file = new File(["zip"], "export.zip");
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.import.fileLabel")),
      {
        target: { files: [file] },
      },
    );
    fireEvent.click(screen.getByText(t("serverCreate.import.submit")));
  }

  it("surfaces a 409 slug_taken on import instead of failing silently (#3022)", async () => {
    // The create path routes `slug_taken` to its slug FIELD, but the import tab
    // has no slug field, so the reason must reach a toast there. Import assigns
    // the address itself, so the message is a plain retry rather than a field
    // complaint.
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(409, { reason: "slug_taken" }),
    );
    await submitImport();

    expect(
      (
        await screen.findByText(t("serverCreate.import.error.slug_taken"))
      ).closest(".toast"),
    ).not.toBeNull();
    expect(
      screen.queryByText(t("serverCreate.genericError")),
    ).not.toBeInTheDocument();
    // Not the create tab's inline slug-field string: that one tells the operator
    // to choose another address, which they never supplied here.
    expect(
      screen.queryByText(t("serverCreate.error.slug_taken")),
    ).not.toBeInTheDocument();
    expect(lastPath).toBe(`/communities/${CID}/servers/new`);
  });

  // The row committed but the import did not finish: the archive's publish or
  // its plugin rows failed, so the server exists, incomplete.
  it("opens a server imported incomplete and names the remedy (503 seed_failed)", async () => {
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(503, { reason: "seed_failed", server_id: "s-partial" }),
    );
    await submitImport();

    const message = t("serverCreate.import.error.seed_failed");
    expect((await screen.findByText(message)).closest(".toast")).not.toBeNull();
    expect(message).toMatch(/^The server was created, but/);
    expect(message).toMatch(/Delete it and import it again\.$/);
    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-partial`);
    });
  });

  // Importing again fails the same way until a Bedrock port is free.
  it("names the Bedrock ports and opens the incomplete server (503 bedrock_port_range_exhausted, #5843)", async () => {
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(503, {
        reason: "bedrock_port_range_exhausted",
        server_id: "s-partial",
      }),
    );
    await submitImport();

    const message = t("serverCreate.import.error.bedrock_port_range_exhausted");
    expect((await screen.findByText(message)).closest(".toast")).not.toBeNull();
    expect(message).toMatch(/no Bedrock port is free/);
    expect(message).toMatch(/delete this server and import it again\.$/);
    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-partial`);
    });
  });

  // A delete removed the server before the import finished: the 503 names no
  // server, so the wizard stays and says to import again.
  it("stays on the form and says to import again when the 503 seed_failed names no server", async () => {
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(503, { reason: "seed_failed" }),
    );
    await submitImport();

    const message = t("serverCreate.import.error.seed_failed_deleted");
    expect((await screen.findByText(message)).closest(".toast")).not.toBeNull();
    expect(message).toMatch(/deleted before the import finished/);
    expect(message).toMatch(/Import it again\.$/);
    expect(lastPath).toBe(`/communities/${CID}/servers/new`);
  });

  it("shows a name-field reason inline on the import name field", async () => {
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, { reason: "invalid_server_name" }),
    );
    await submitImport();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      t("serverCreate.error.invalid_server_name"),
    );
    expect(alert.closest(".field")).toContainElement(
      screen.getByLabelText(t("serverCreate.nameLabel")),
    );
    expect(document.querySelector(".toast")).toBeNull();
  });

  // An earlier refusal of the name must not hide why Import is held.
  it("shows the length message over an earlier server error", async () => {
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, { reason: "invalid_server_name" }),
    );
    await submitImport();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      t("serverCreate.error.invalid_server_name"),
    );

    fireEvent.change(screen.getByLabelText(t("serverCreate.nameLabel")), {
      target: { value: "a".repeat(101) },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      t("serverCreate.nameTooLong", { max: 100 }),
    );
  });

  // Once the whole body is sent the API runs the import to its end, so an abort
  // would only hide a server that still appears.
  it("offers Cancel while the body uploads, not once it is all sent (#4827)", async () => {
    resetUploadProgress();
    let onProgress: (loaded: number, total: number) => void = () => {};
    let respond: (server: { id: string }) => void = () => {};
    mockPostFormWithProgress.mockImplementation(
      (_path, _form, progress) =>
        new Promise((resolve) => {
          onProgress = progress;
          respond = resolve;
        }),
    );
    await submitImport();
    const cancel = () =>
      screen.queryByRole("button", { name: t("common.cancel") });

    // The bar rounds this to 100 %, but the last byte is not sent yet.
    act(() => onProgress(999, 1000));
    expect(cancel()).toBeInTheDocument();

    act(() => onProgress(1000, 1000));
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
    expect(cancel()).toBeNull();
    // The store withholds it too, so no other surface offers it.
    expect(renderHook(() => useUploadProgress()).result.current).toMatchObject([
      { cancel: undefined },
    ]);

    respond({ id: "s-imported" });
    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-imported`);
    });
  });

  // The uploads are one shared store, so another surface's shows here too.
  // The form hides Cancel for any upload whose body is sent.
  it("offers no Cancel on another upload's bar once its body is sent (#4996)", async () => {
    resetUploadProgress();
    const upload = startUpload("b.tar.gz", 1000);
    upload.onProgress(1000, 1000);
    renderPage(`/communities/${CID}/servers/new#import`);

    expect(await screen.findByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
    expect(
      screen.queryByRole("button", { name: t("common.cancel") }),
    ).toBeNull();

    act(() => upload.end());
  });
});

describe("ServerCreatePage import deep link (#540)", () => {
  it("deep-links to the import tab via the #import hash", async () => {
    renderPage(`/communities/${CID}/servers/new#import`);
    expect(
      await screen.findByText(t("serverCreate.import.heading")),
    ).toBeInTheDocument();
    expect(activeTab()).toBe(t("serverCreate.tab.import"));
  });
});

describe("modpack tab (#4987)", () => {
  const PROJECT = {
    project_id: "AANobbMI",
    slug: "cobble-pack",
    title: "Cobble Pack",
    author: "steve",
    description: "A pack",
    downloads: 1234,
    icon_url: null,
    categories: [],
  };
  function version(id: string, loaders: string[]) {
    return {
      version_id: id,
      version_number: `${id}-number`,
      name: id,
      loaders,
      game_versions: ["1.21.1"],
      date_published: "2026-12-01T00:00:00Z",
      dependencies: [],
      files: [],
    };
  }
  const CREATED = {
    server: { id: "s-pack" },
    modpack: {
      name: "Cobble Pack",
      version_id: "V1",
      loader: "fabric-loader",
      loader_version: "0.16.14",
      mods: 3,
      client_only: 1,
      files: 2,
      skipped: 0,
    },
  };

  // The search answers the pack only for the query "cobble", so the list
  // shows what the typed search found.
  function modpackGet(path: string) {
    if (path.startsWith(`/api/communities/${CID}/modpacks/search`)) {
      const hits = path.includes("q=cobble")
        ? [{ ...PROJECT, latest_game_versions: ["1.21.1"] }]
        : [];
      return Promise.resolve({ hits, total_hits: hits.length, offset: 0 });
    }
    if (path === `/api/communities/${CID}/modpacks/projects/AANobbMI`) {
      return Promise.resolve({
        project: { ...PROJECT, body: "", game_versions: [], loaders: [] },
        versions: [version("V1", ["fabric"]), version("V2", ["quilt"])],
      });
    }
    return defaultGet(path);
  }

  beforeEach(() => {
    mockApi.get.mockImplementation(modpackGet);
  });

  async function openProject() {
    renderPage(`/communities/${CID}/servers/new#modpack`);
    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.modpack.searchLabel")),
      { target: { value: "cobble" } },
    );
    fireEvent.click(await screen.findByText("Cobble Pack"));
  }

  async function pickFromSearch() {
    await openProject();
    fireEvent.click(await screen.findByRole("radio", { name: /V1-number/ }));
    fireEvent.change(screen.getByLabelText(t("serverCreate.nameLabel")), {
      target: { value: "packed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
  }

  async function submitUpload(file = new File(["pack"], "pack.mrpack")) {
    renderPage(`/communities/${CID}/servers/new#modpack`);
    fireEvent.click(
      await screen.findByLabelText(t("serverCreate.modpack.sourceUpload")),
    );
    fireEvent.change(
      screen.getByLabelText(t("serverCreate.modpack.fileLabel")),
      { target: { files: [file] } },
    );
    fireEvent.change(screen.getByLabelText(t("serverCreate.nameLabel")), {
      target: { value: "packed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );
  }

  // Under the heading, one lead says what the server gets from the pack, and
  // a list under it holds the two caveats.
  it("says what the server gets in one lead, and lists the two caveats under it", async () => {
    renderPage(`/communities/${CID}/servers/new#modpack`);
    const lead = (await screen.findByText(t("serverCreate.modpack.heading")))
      .nextElementSibling as HTMLElement;
    const list = lead.nextElementSibling as HTMLElement;

    expect(list.tagName).toBe("UL");
    expect(lead.tagName).toBe("P");
    expect(lead).toHaveTextContent(t("serverCreate.modpack.lead"));
    expect(Array.from(list.children, (item) => item.textContent)).toEqual([
      t("serverCreate.modpack.clientOnly"),
      t("serverCreate.modpack.loaderBuild"),
    ]);
  });

  it("lists the packs a search finds, and creates from the picked version", async () => {
    mockApi.post.mockResolvedValue(CREATED);
    await pickFromSearch();

    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-pack`);
    });
    const [path, init] = mockApi.post.mock.calls[0];
    expect(path).toBe(`/api/communities/${CID}/servers/modpack/catalog`);
    expect(JSON.parse(init.body)).toMatchObject({
      name: "packed",
      project_id: "AANobbMI",
      version_id: "V1",
    });
  });

  it("moves the focus from a picked pack to its versions, and back (#5909)", async () => {
    renderPage(`/communities/${CID}/servers/new#modpack`);
    fireEvent.change(
      await screen.findByLabelText(t("serverCreate.modpack.searchLabel")),
      { target: { value: "cobble" } },
    );
    const hit = await screen.findByRole("button", { name: /Cobble Pack/ });
    act(() => hit.focus());
    fireEvent.click(hit);
    const region = screen.getByRole("group", {
      name: t("serverCreate.tab.modpack"),
    });
    expect(region).toHaveFocus();

    const versions = await screen.findByRole("radiogroup", {
      name: /Cobble Pack/,
    });
    expect(region).toHaveFocus();
    expect(region).toHaveAccessibleName(t("serverCreate.tab.modpack"));
    expect(region).toContainElement(versions);

    const back = screen.getByRole("button", { name: t("plugins.search.back") });
    act(() => back.focus());
    fireEvent.click(back);
    const search = await screen.findByLabelText(
      t("serverCreate.modpack.searchLabel"),
    );
    expect(region).toHaveFocus();
    expect(region).toHaveAccessibleName(t("serverCreate.tab.modpack"));
    expect(region).toContainElement(search);
  });

  it("announces what a search and a pack's versions came to (#5891)", async () => {
    mockApi.get.mockImplementation((path: string) =>
      path.includes("q=down")
        ? Promise.reject(new ApiError(502, { reason: "x" }))
        : modpackGet(path),
    );
    renderPage(`/communities/${CID}/servers/new#modpack`);
    const box = await screen.findByLabelText(
      t("serverCreate.modpack.searchLabel"),
    );
    const search = (value: string) =>
      fireEvent.change(box, { target: { value } });
    const status = (
      await screen.findByText(t("serverCreate.modpack.searchLoading"))
    ).closest("p");
    expect(status).toHaveRole("status");
    await waitFor(() =>
      expect(status).toHaveTextContent(t("plugins.search.empty")),
    );
    search("cobble");
    await waitFor(() =>
      expect(status).toHaveTextContent(t("plugins.search.count", { count: 1 })),
    );
    search("down");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      t("serverCreate.modpack.searchError"),
    );

    search("cobble");
    fireEvent.click(await screen.findByText("Cobble Pack"));
    const versions = (
      await screen.findByText(t("serverCreate.modpack.versionsLoading"))
    ).closest("p");
    await waitFor(() =>
      expect(versions).toHaveTextContent(
        t("plugins.search.versionCount", { count: 2 }),
      ),
    );
    expect(versions).toHaveRole("status");
    expect(versions).toBeInTheDocument();
  });

  it("lists a version for a loader no server runs, and does not let it be picked", async () => {
    await openProject();

    expect(
      await screen.findByRole("radio", { name: /V2-number/ }),
    ).toBeDisabled();
    expect(screen.getByRole("radio", { name: /V1-number/ })).toBeEnabled();
  });

  // Modrinth names a version's loaders by its own ids. A loader the UI knows
  // shows by its name, and any other id as it came.
  it("names each version's loaders", async () => {
    mockApi.get.mockImplementation((path: string) =>
      path === `/api/communities/${CID}/modpacks/projects/AANobbMI`
        ? Promise.resolve({
            project: { ...PROJECT, body: "", game_versions: [], loaders: [] },
            versions: [
              version("V4", [
                "fabric",
                "forge",
                "neoforge",
                "quilt",
                "example-loader",
              ]),
            ],
          })
        : modpackGet(path),
    );
    await openProject();

    const radio = await screen.findByRole("radio", { name: /V4-number/ });
    expect(radio.closest("label")).toHaveTextContent(
      t("serverCreate.modpack.versionMeta", {
        loaders: "Fabric, Forge, NeoForge, Quilt, example-loader",
        versions: "1.21.1",
      }),
    );
  });

  // NeoForge is a server type, but no modpack makes a server of it.
  it("says why a NeoForge pack's version cannot be picked", async () => {
    mockApi.get.mockImplementation((path: string) =>
      path === `/api/communities/${CID}/modpacks/projects/AANobbMI`
        ? Promise.resolve({
            project: { ...PROJECT, body: "", game_versions: [], loaders: [] },
            versions: [version("V3", ["neoforge"])],
          })
        : modpackGet(path),
    );
    await openProject();

    const radio = await screen.findByRole("radio", { name: /V3-number/ });
    expect(radio).toBeDisabled();
    const reason = t("serverCreate.modpack.loaderUnsupported");
    expect(reason).toMatch(/only from a pack for Fabric or Forge/);
    expect(radio.closest("label")).toHaveTextContent(reason);
  });

  it("posts a chosen .mrpack as multipart", async () => {
    mockPostFormWithProgress.mockResolvedValue(CREATED);
    await submitUpload();

    await waitFor(() => {
      expect(lastPath).toBe(`/communities/${CID}/servers/s-pack`);
    });
    const [path, form] = mockPostFormWithProgress.mock.calls[0];
    expect(path).toBe(`/api/communities/${CID}/servers/modpack`);
    expect(form).toBeInstanceOf(FormData);
    expect((form.get("file") as File).name).toBe("pack.mrpack");
    expect(form.get("name")).toBe("packed");
  });

  it("starts another community's wizard empty, and leaves it there when a create ends (#5632)", async () => {
    let answer = (_server: { id: string }) => {};
    mockApi.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderPage();
    await reachConfigStep();
    fireEvent.click(
      screen.getByRole("button", { name: t("serverCreate.create") }),
    );

    act(() => void go("/communities/c2/servers/new"));
    expect(
      await screen.findByText(t("serverCreate.typeHeading")),
    ).toBeInTheDocument();
    await act(async () => answer({ id: "s-new" }));

    expect(lastPath).toBe("/communities/c2/servers/new");
    expect(
      await screen.findByText(t("serverCreate.created", { name: "survival" })),
    ).toBeInTheDocument();
  });

  // The form left, and the request it sent answered after that.
  describe("an answer after the form was left (#5587)", () => {
    async function submitNew() {
      renderPage();
      await reachConfigStep();
      fireEvent.click(
        screen.getByRole("button", { name: t("serverCreate.create") }),
      );
    }
    const created = (name: string) => t("serverCreate.created", { name });
    const BAD_NAME = new ApiError(422, { reason: "invalid_server_name" });
    const INCOMPLETE = new ApiError(503, {
      reason: "seed_failed",
      server_id: "s-partial",
    });

    it.each([
      ["a create", submitNew, { id: "s-new" }, () => created("survival")],
      ["an import", submitImport, { id: "s-new" }, () => created("restored")],
      [
        "a modpack creation",
        pickFromSearch,
        CREATED,
        () =>
          t("serverCreate.modpack.created", {
            mods: 3,
            clientOnly: 1,
            loader: "Fabric",
            loaderVersion: "0.16.14",
          }),
      ],
      [
        "a create left incomplete",
        submitNew,
        INCOMPLETE,
        () => t("serverCreate.error.seed_failed"),
      ],
      [
        "a refusal of a field",
        submitNew,
        BAD_NAME,
        () => t("serverCreate.error.invalid_server_name"),
      ],
    ])(
      "shows a toast and opens nothing, for %s",
      async (_label, submit, answer, message) => {
        let settle = () => {};
        const answered = new Promise((resolve, reject) => {
          settle = () =>
            answer instanceof Error ? reject(answer) : resolve(answer);
        });
        mockApi.post.mockReturnValue(answered);
        mockPostFormWithProgress.mockReturnValue(answered);
        await submit();

        act(() => void go("/elsewhere"));
        await act(async () => settle());

        expect(lastPath).toBe("/elsewhere");
        expect(
          (await screen.findByText(message())).closest(".toast"),
        ).not.toBeNull();
      },
    );
  });

  it.each([
    [
      "a create",
      async () => {
        renderPage();
        await reachConfigStep();
        fireEvent.click(
          screen.getByRole("button", { name: t("serverCreate.create") }),
        );
      },
    ],
    ["an import", submitImport],
    ["a modpack creation", pickFromSearch],
  ])(
    "names the missing permission and reads the set again when %s is refused (#5677)",
    async (_label, submit) => {
      const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
      const denied = new ApiError(403, {
        reason: "forbidden",
        permission: "server:create",
      });
      mockApi.post.mockRejectedValue(denied);
      mockPostFormWithProgress.mockRejectedValue(denied);
      await submit();

      expect(await screen.findByRole("alert")).toHaveTextContent(
        t("permissions.deniedNamed", { permission: "server:create" }),
      );
      expect(screen.getAllByRole("alert")).toHaveLength(1);
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: capabilitiesKey(CID),
      });
      invalidate.mockRestore();
    },
  );

  // A loader the UI knows shows by its name, and any other id as it came.
  it("names the loaders of a pack no server type runs", async () => {
    mockPostFormWithProgress.mockRejectedValue(
      new ApiError(422, {
        reason: "unsupported_modpack_loader",
        loaders: [
          "fabric-loader",
          "forge",
          "neoforge",
          "quilt-loader",
          "example-loader",
        ],
      }),
    );
    await submitUpload();

    const message = await screen.findByText(/Quilt/);
    expect(message.closest(".toast")).not.toBeNull();
    expect(message).toHaveTextContent(
      t("serverCreate.modpack.error.unsupported_modpack_loader", {
        loaders: "Fabric, Forge, NeoForge, Quilt, example-loader",
      }),
    );
  });

  // Report `loaded` of `total` bytes sent, then fail the upload with `error`.
  function failUploadAfter(loaded: number, total: number, error: unknown) {
    mockPostFormWithProgress.mockImplementation(
      (_path, _form, onProgress: (loaded: number, total: number) => void) => {
        onProgress(loaded, total);
        return Promise.reject(error);
      },
    );
  }

  // A large pack can outlast the tunnel's 125 seconds: the creation runs on, so
  // the page must not say it failed.
  it.each([
    ["a lost connection on the search door", "search", new TypeError("x")],
    ["a lost upload", "upload", new ApiError(0, undefined)],
    ["a proxy's 524 page", "upload", new ApiError(524, undefined)],
  ])(
    "says the server may still be created after %s",
    async (_label, door, error) => {
      mockApi.post.mockRejectedValue(error);
      // The whole body went out, so the API may be creating the server.
      failUploadAfter(100, 100, error);
      await (door === "search" ? pickFromSearch() : submitUpload());

      const message = t("serverCreate.modpack.error.noAnswer");
      expect(
        (await screen.findByText(message)).closest(".toast"),
      ).not.toBeNull();
      expect(message).toMatch(/may still be being created/);
      expect(lastPath).toBe(`/communities/${CID}/servers/new`);
    },
  );

  // An upload cut short says so. It does not say nothing was created: the
  // browser re-sends a request whose reused connection drops, so the API may
  // hold the whole pack while the last progress event was partial.
  it("says the upload failed when the connection drops before the pack is sent", async () => {
    failUploadAfter(10, 100, new ApiError(0, undefined));
    await submitUpload();

    const message = t("serverCreate.modpack.error.uploadFailed");
    expect((await screen.findByText(message)).closest(".toast")).not.toBeNull();
    expect(message).toMatch(/Check the server list/);
    expect(message).not.toMatch(/nothing was created/);
    expect(
      screen.queryByText(t("serverCreate.modpack.error.noAnswer")),
    ).toBeNull();
    expect(lastPath).toBe(`/communities/${CID}/servers/new`);
  });

  // No progress event means no byte is known to have gone out, whatever the
  // file's size.
  it("says the upload failed when a 0-byte pack fails before any progress", async () => {
    mockPostFormWithProgress.mockRejectedValue(new ApiError(0, undefined));
    await submitUpload(new File([], "empty.mrpack"));

    expect(
      (
        await screen.findByText(t("serverCreate.modpack.error.uploadFailed"))
      ).closest(".toast"),
    ).not.toBeNull();
  });

  it("has every message in English and in Japanese", () => {
    const keys = (Object.keys(en) as TranslationKey[]).filter(
      (key) =>
        key === "serverCreate.tab.modpack" ||
        key.startsWith("serverCreate.modpack."),
    );
    expect(keys.length).toBeGreaterThan(0);
    for (const key of keys) {
      expect(en[key], key).not.toBe("");
      expect(ja[key], key).toMatch(/[぀-ヿ一-鿿]/);
    }
  });
});
