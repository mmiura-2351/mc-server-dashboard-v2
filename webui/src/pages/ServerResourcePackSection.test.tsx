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
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { meta } from "../test/meta.ts";
import { installMockWebSocket, MockWebSocket } from "../test/mockWebSocket.ts";
import { ServerDetailPage } from "./ServerDetailPage.tsx";

const CID = "c1";
const SID = "s1";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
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

// Only `downloadFile` is stubbed; the rest of the module stays real so the
// export the detail page reaches for (`saveUrlAs`) survives the mock.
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

function server(overrides: Record<string, unknown> = {}) {
  return {
    id: SID,
    community_id: CID,
    name: "survival",
    server_type: "paper",
    mc_edition: "java",
    mc_version: "1.21.6",
    game_port: 25565,
    desired_state: "stopped",
    observed_state: "stopped",
    observed_at: null,
    assigned_worker_id: null,
    config: {},
    slug: "survival",
    join_hostname: null,
    ...overrides,
  };
}

const PACK = {
  id: "pack-1",
  display_name: "My Texture Pack",
  filename: "my-pack.zip",
  description: null,
  download_url: "https://cdn.example.com/packs/pack-1/my-pack.zip",
  size_bytes: 1048576,
  sha1_hash: "aabbccdd11223344",
  sha256_hash: "deadbeef",
  created_at: "2026-06-10T00:00:00Z",
  updated_at: "2026-06-10T00:00:00Z",
  uploaded_by: "user-1",
};

const ASSIGNMENT = {
  assigned_at: "2026-06-15T00:00:00Z",
  assigned_by: "user-1",
  require_resource_pack: false,
  resource_pack: PACK,
  resource_pack_prompt: null as string | null,
};

// Route api.get by path: server detail, resource-pack assignment, resource-packs
// library list, meta (consumed by the Settings tab).
function routeGet(
  opts: {
    srv?: Record<string, unknown>;
    assignment?: typeof ASSIGNMENT | null;
    packs?: (typeof PACK)[];
    assignmentError?: unknown;
    packsError?: unknown;
  } = {},
) {
  const srv = server(opts.srv);
  const assignment = opts.assignment === undefined ? null : opts.assignment;
  const packs = opts.packs ?? [PACK];
  mockApi.get.mockImplementation((path: string) => {
    if (path.endsWith("/resource-pack")) {
      if (opts.assignmentError !== undefined) {
        return Promise.reject(opts.assignmentError);
      }
      // "No pack assigned" is a 200 with a null body, not a 404.
      return Promise.resolve(assignment);
    }
    if (path === "/api/resource-packs") {
      if (opts.packsError !== undefined) {
        return Promise.reject(opts.packsError);
      }
      return Promise.resolve({ resource_packs: packs });
    }
    if (path === "/api/meta") {
      return Promise.resolve(meta());
    }
    return Promise.resolve(srv);
  });
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <MemoryRouter initialEntries={[`/communities/${CID}/servers/${SID}`]}>
      <QueryClientProvider client={queryClient}>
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
}

async function openSettings() {
  renderPage();
  await screen.findByText("survival");
  fireEvent.click(
    screen.getByRole("tab", { name: t("serverDetail.tab.settings") }),
  );
}

function dialogSubmit() {
  const dialog = screen.getByRole("dialog");
  return dialog.querySelector(".modal-foot .btn.primary") as HTMLButtonElement;
}

function removeConfirm() {
  const dialog = screen.getByRole("dialog");
  return dialog.querySelector(".modal-foot .btn.danger") as HTMLButtonElement;
}

let restoreWs: () => void;
beforeEach(() => {
  setAccessToken("tok-1");
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.patch.mockReset();
  mockApi.delete.mockReset();
  mockDownload.downloadFile.mockReset();
  mockCan = () => true;
  restoreWs = installMockWebSocket();
});

afterEach(() => {
  restoreWs();
  vi.clearAllMocks();
});

describe("ServerResourcePackSection — assignment load error", () => {
  it("shows the load error and suppresses assignment controls", async () => {
    routeGet({ assignmentError: new ApiError(500, {}) });
    await openSettings();

    expect(
      await screen.findByText(t("serverDetail.resourcePack.loadError")),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    ).not.toBeInTheDocument();
  });
});

describe("ServerResourcePackSection — pack library load error", () => {
  it("does not call the library empty when it could not be read (#5748)", async () => {
    routeGet({ packsError: new ApiError(500, {}) });
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      t("resourcePacks.loadError"),
    );
    expect(
      screen.queryByText(t("serverDetail.resourcePack.assignDialog.empty")),
    ).not.toBeInTheDocument();
  });
});

describe("ServerResourcePackSection — action gating", () => {
  it("shows the 'no pack assigned' message when none is assigned", async () => {
    routeGet({ assignment: null });
    await openSettings();

    expect(
      await screen.findByText(t("serverDetail.resourcePack.none")),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "hides Assign without server:update",
      null,
      false,
      false,
      "assign",
      "hidden",
    ],
    [
      "disables Assign while the server is running",
      null,
      true,
      true,
      "assign",
      "disabled",
    ],
    [
      "hides Change and Remove without server:update",
      ASSIGNMENT,
      false,
      false,
      "assigned",
      "hidden",
    ],
    [
      "disables Change and Remove while the server is running",
      ASSIGNMENT,
      true,
      true,
      "assigned",
      "disabled",
    ],
  ] as const)(
    "%s",
    async (_caseId, assignment, canUpdate, serverRunning, actionSet, outcome) => {
      mockCan = canUpdate ? () => true : (code) => code !== "server:update";
      routeGet({
        srv: serverRunning
          ? { observed_state: "running", desired_state: "running" }
          : undefined,
        assignment,
      });
      await openSettings();

      if (assignment === null) {
        await screen.findByText(t("serverDetail.resourcePack.none"));
      } else {
        await screen.findByText(PACK.display_name);
      }

      const buttonNames =
        actionSet === "assign"
          ? [t("serverDetail.resourcePack.assign")]
          : [
              t("serverDetail.resourcePack.change"),
              t("serverDetail.resourcePack.remove"),
            ];
      for (const name of buttonNames) {
        const button = screen.queryByRole("button", { name });
        if (outcome === "hidden") {
          expect(button).not.toBeInTheDocument();
        } else {
          expect(button).toBeInTheDocument();
          expect(button).toBeDisabled();
        }
      }

      if (serverRunning) {
        expect(
          screen.getByText(t("serverDetail.resourcePack.notAtRest")),
        ).toBeInTheDocument();
      }
    },
  );
});

describe("ServerResourcePackSection — assigned state", () => {
  it.each([
    [
      "pack details",
      ASSIGNMENT,
      [
        [PACK.display_name, 1],
        [PACK.filename, 1],
        ["1.0 MiB", 1],
        [PACK.sha1_hash, 1],
        [t("serverDetail.resourcePack.notRequired"), 1],
        [t("serverDetail.resourcePack.promptNone"), 1],
      ],
    ],
    [
      "required option",
      { ...ASSIGNMENT, require_resource_pack: true },
      [[t("serverDetail.resourcePack.required"), 2]],
    ],
    [
      "custom prompt option",
      { ...ASSIGNMENT, resource_pack_prompt: "Please accept the pack!" },
      [["Please accept the pack!", 1]],
    ],
    [
      "null prompt option",
      { ...ASSIGNMENT, resource_pack_prompt: null },
      [[t("serverDetail.resourcePack.promptNone"), 1]],
    ],
  ] as const)("renders %s", async (_caseId, assignment, expectedRows) => {
    routeGet({ assignment });
    await openSettings();

    await screen.findByText(PACK.display_name);
    for (const [text, minimumOccurrences] of expectedRows) {
      expect(screen.getAllByText(text).length).toBeGreaterThanOrEqual(
        minimumOccurrences,
      );
    }
  });
});

describe("ServerResourcePackSection — assign flow", () => {
  it("opens the assign dialog and submits", async () => {
    routeGet({ assignment: null });
    mockApi.post.mockResolvedValue(ASSIGNMENT);
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    );

    const select = await screen.findByRole("combobox");
    expect(select).toBeInTheDocument();

    const submit = dialogSubmit();
    expect(submit).toBeDisabled();

    fireEvent.change(select, { target: { value: PACK.id } });
    expect(submit).not.toBeDisabled();

    fireEvent.click(submit);

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/resource-pack`,
        {
          body: JSON.stringify({
            resource_pack_id: PACK.id,
            require_resource_pack: false,
            resource_pack_prompt: null,
          }),
        },
      ),
    );
  });

  it("sends require_resource_pack and resource_pack_prompt when set", async () => {
    routeGet({ assignment: null });
    mockApi.post.mockResolvedValue(ASSIGNMENT);
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    );

    const select = await screen.findByRole("combobox");
    fireEvent.change(select, { target: { value: PACK.id } });

    fireEvent.click(screen.getByRole("checkbox"));

    // The text input inside the dialog, not one of the settings form's.
    const dialog = screen.getByRole("dialog");
    const promptInput = dialog.querySelector(
      'input[type="text"]',
    ) as HTMLInputElement;
    fireEvent.change(promptInput, {
      target: { value: "Accept our texture pack!" },
    });

    fireEvent.click(dialogSubmit());

    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/resource-pack`,
        {
          body: JSON.stringify({
            resource_pack_id: PACK.id,
            require_resource_pack: true,
            resource_pack_prompt: "Accept our texture pack!",
          }),
        },
      ),
    );
  });

  it("leaves the assign dialog opened next, and its prompt, as they were at a cancelled assign's answer", async () => {
    routeGet({ assignment: null });
    let answer = () => {};
    mockApi.post.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(ASSIGNMENT);
      }),
    );
    await openSettings();
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("serverDetail.resourcePack.assign"),
        }),
      );
    // The text input inside the dialog, not one of the settings form's.
    const prompt = () =>
      screen
        .getByRole("dialog")
        .querySelector('input[type="text"]') as HTMLInputElement;
    const assignmentReads = () =>
      mockApi.get.mock.calls.filter(([path]) =>
        String(path).endsWith("/resource-pack"),
      ).length;
    await open();
    fireEvent.change(await screen.findByRole("combobox"), {
      target: { value: PACK.id },
    });
    fireEvent.change(prompt(), { target: { value: "First" } });
    fireEvent.click(dialogSubmit());
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: t("common.cancel"),
      }),
    );
    await open();
    await screen.findByRole("combobox");
    fireEvent.change(prompt(), { target: { value: "Second" } });
    const reads = assignmentReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("serverDetail.resourcePack.assigned")),
    ).toBeInTheDocument();
    await waitFor(() => expect(assignmentReads()).toBeGreaterThan(reads));
    expect(prompt()).toHaveValue("Second");
  });

  it("shows the empty message when no packs are available", async () => {
    routeGet({ assignment: null, packs: [] });
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    );

    expect(
      await screen.findByText(
        t("serverDetail.resourcePack.assignDialog.empty"),
      ),
    ).toBeInTheDocument();
  });
});

describe("ServerResourcePackSection — unassign flow", () => {
  it("opens the remove dialog and submits", async () => {
    routeGet({ assignment: ASSIGNMENT });
    mockApi.delete.mockResolvedValue(undefined);
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.remove"),
      }),
    );

    expect(
      screen.getByText(t("serverDetail.resourcePack.removeDialog.body")),
    ).toBeInTheDocument();

    fireEvent.click(removeConfirm());

    await waitFor(() =>
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/resource-pack`,
      ),
    );
  });

  it("cancels the remove dialog", async () => {
    routeGet({ assignment: ASSIGNMENT });
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.remove"),
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));

    expect(
      screen.queryByText(t("serverDetail.resourcePack.removeDialog.body")),
    ).not.toBeInTheDocument();
    // A send would have reached the API by now.
    await act(async () => {});
    expect(mockApi.delete).not.toHaveBeenCalled();
  });

  it("leaves the remove dialog opened next as it was at a cancelled removal's answer", async () => {
    routeGet({ assignment: ASSIGNMENT });
    let answer = () => {};
    mockApi.delete.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(undefined);
      }),
    );
    await openSettings();
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("serverDetail.resourcePack.remove"),
        }),
      );
    const assignmentReads = () =>
      mockApi.get.mock.calls.filter(([path]) =>
        String(path).endsWith("/resource-pack"),
      ).length;
    await open();
    fireEvent.click(removeConfirm());
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await open();
    const reads = assignmentReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("serverDetail.resourcePack.unassigned")),
    ).toBeInTheDocument();
    await waitFor(() => expect(assignmentReads()).toBeGreaterThan(reads));
    expect(
      screen.getByText(t("serverDetail.resourcePack.removeDialog.body")),
    ).toBeInTheDocument();
  });
});

describe("ServerResourcePackSection — unsettled mutation errors", () => {
  it.each([
    ["assign", null],
    ["unassign", ASSIGNMENT],
  ] as const)(
    "shows the unsettled error for %s",
    async (action, assignment) => {
      routeGet({ assignment });
      if (action === "assign") {
        mockApi.post.mockRejectedValue(
          new ApiError(409, { reason: "server_unsettled" }),
        );
      } else {
        mockApi.delete.mockRejectedValue(
          new ApiError(409, { reason: "server_unsettled" }),
        );
      }
      await openSettings();

      if (action === "assign") {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.assign"),
          }),
        );
        const select = await screen.findByRole("combobox");
        fireEvent.change(select, { target: { value: PACK.id } });
        fireEvent.click(dialogSubmit());
      } else {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.remove"),
          }),
        );
        fireEvent.click(removeConfirm());
      }

      expect(
        await screen.findByText(t("serverDetail.error.unsettled")),
      ).toBeInTheDocument();
    },
  );
});

describe("ServerResourcePackSection — server.properties past 4 MiB", () => {
  // The change would take server.properties past 4 MiB, as written or after the
  // next start, and the API refused it before anything changed.
  it.each([
    ["assign", null],
    ["unassign", ASSIGNMENT],
  ] as const)(
    "toasts what to shorten on a 413 file_too_large (%s)",
    async (action, assignment) => {
      routeGet({ assignment });
      const refused = new ApiError(413, { reason: "file_too_large" });
      if (action === "assign") {
        mockApi.post.mockRejectedValue(refused);
      } else {
        mockApi.delete.mockRejectedValue(refused);
      }
      await openSettings();

      if (action === "assign") {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.assign"),
          }),
        );
        const select = await screen.findByRole("combobox");
        fireEvent.change(select, { target: { value: PACK.id } });
        fireEvent.click(dialogSubmit());
      } else {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.remove"),
          }),
        );
        fireEvent.click(removeConfirm());
      }

      expect(
        (
          await screen.findByText(t("serverDetail.error.propertiesTooLarge"))
        ).closest(".toast"),
      ).not.toBeNull();
    },
  );
});

describe("ServerResourcePackSection — a pack an older Java would misread", () => {
  // After the change, a Java the server may run on would misread a pack or
  // another platform-managed key in server.properties, and the API refused it
  // before anything changed.
  it.each([
    ["assign", null],
    ["unassign", ASSIGNMENT],
  ] as const)(
    "toasts what to fix on a 422 platform_managed_key (%s)",
    async (action, assignment) => {
      routeGet({ assignment });
      const refused = new ApiError(422, {
        reason: "platform_managed_key",
        key: "resource-pack",
      });
      if (action === "assign") {
        mockApi.post.mockRejectedValue(refused);
      } else {
        mockApi.delete.mockRejectedValue(refused);
      }
      await openSettings();

      if (action === "assign") {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.assign"),
          }),
        );
        const select = await screen.findByRole("combobox");
        fireEvent.change(select, { target: { value: PACK.id } });
        fireEvent.click(dialogSubmit());
      } else {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.remove"),
          }),
        );
        fireEvent.click(removeConfirm());
      }

      expect(
        (
          await screen.findByText(t("serverDetail.error.platformManagedKey"))
        ).closest(".toast"),
      ).not.toBeNull();
    },
  );
});

describe("ServerResourcePackSection — storage failure", () => {
  // Writing or reading server.properties failed, and the same action is safe to
  // retry: the assign's write answers 503 seed_failed, the reads and the
  // unassign's write 503 storage_unavailable.
  it.each([
    ["seed_failed", "assign", null],
    ["storage_unavailable", "unassign", ASSIGNMENT],
  ] as const)(
    "toasts a retryable storage message on a 503 %s (%s)",
    async (reason, action, assignment) => {
      routeGet({ assignment });
      const failed = new ApiError(503, { reason });
      if (action === "assign") {
        mockApi.post.mockRejectedValue(failed);
      } else {
        mockApi.delete.mockRejectedValue(failed);
      }
      await openSettings();

      if (action === "assign") {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.assign"),
          }),
        );
        const select = await screen.findByRole("combobox");
        fireEvent.change(select, { target: { value: PACK.id } });
        fireEvent.click(dialogSubmit());
      } else {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.remove"),
          }),
        );
        fireEvent.click(removeConfirm());
      }

      expect(
        (
          await screen.findByText(
            t("serverDetail.resourcePack.storageUnavailable"),
          )
        ).closest(".toast"),
      ).not.toBeNull();
    },
  );

  it("shows the assignment an assign's 503 seed_failed committed", async () => {
    // The assignment commits before the server.properties write.
    routeGet({ assignment: null });
    mockApi.post.mockImplementation(async () => {
      routeGet({ assignment: ASSIGNMENT });
      throw new ApiError(503, { reason: "seed_failed" });
    });
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    );
    const select = await screen.findByRole("combobox");
    fireEvent.change(select, { target: { value: PACK.id } });
    fireEvent.click(dialogSubmit());

    expect(await screen.findByText(PACK.sha1_hash)).toBeInTheDocument();
  });
});

describe("ServerResourcePackSection — a server the stop still holds", () => {
  // A stop holds its Worker until the final snapshot settles, and the API
  // refuses an assign or unassign until the release (409 server_assigned): the
  // actions are held, with the reason.
  const held = { assigned_worker_id: "worker-a" };

  function packCard() {
    return within(
      screen
        .getByRole("heading", { name: t("serverDetail.resourcePack.heading") })
        .closest(".card") as HTMLElement,
    );
  }

  it.each([
    ["Assign", null, [t("serverDetail.resourcePack.assign")]],
    [
      "Change and Remove",
      ASSIGNMENT,
      [
        t("serverDetail.resourcePack.change"),
        t("serverDetail.resourcePack.remove"),
      ],
    ],
  ] as const)(
    "holds %s with the reason",
    async (_actions, assignment, names) => {
      routeGet({ srv: held, assignment });
      await openSettings();

      await screen.findByRole("button", { name: names[0] });
      for (const name of names) {
        expect(packCard().getByRole("button", { name })).toBeDisabled();
      }
      expect(packCard().getByText(t("common.serverAssigned"))).toBeVisible();
      expect(
        packCard().queryByText(t("serverDetail.resourcePack.notAtRest")),
      ).not.toBeInTheDocument();
    },
  );

  // A refusal hold has no bound, so the hint names the refusal.
  it("names the refusal a held server is held for", async () => {
    routeGet({
      srv: { ...held, final_snapshot_refusal: "busy" },
      assignment: null,
    });
    await openSettings();

    await screen.findByRole("button", {
      name: t("serverDetail.resourcePack.assign"),
    });
    expect(packCard().getByText(t("common.serverHeld.busy"))).toBeVisible();
  });

  it("frees the actions on the release frame", async () => {
    routeGet({ srv: held, assignment: ASSIGNMENT });
    await openSettings();

    const change = await screen.findByRole("button", {
      name: t("serverDetail.resourcePack.change"),
    });
    expect(change).toBeDisabled();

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
    await waitFor(() => expect(change).toBeEnabled());
    expect(
      packCard().getByRole("button", {
        name: t("serverDetail.resourcePack.remove"),
      }),
    ).toBeEnabled();
    expect(
      screen.queryByText(t("common.serverAssigned")),
    ).not.toBeInTheDocument();
  });

  it.each(
    (["assign", "unassign"] as const).flatMap((action) =>
      (
        [
          [409, "server_busy", "serverDetail.error.serverBusy"],
          [409, "deletion_incomplete", "common.deletionIncomplete"],
          [404, "not_found", "serverDetail.resourcePack.gone"],
        ] as const
      ).map((refusal) => [action, ...refusal] as const),
    ),
  )(
    "names the cause of an %s's %i %s (#5729)",
    async (action, status, reason, key) => {
      routeGet({ assignment: action === "assign" ? null : ASSIGNMENT });
      const refuse = () => {
        // What a 404 found gone is gone from the next reads too.
        if (status === 404) routeGet({ assignment: null, packs: [] });
        return Promise.reject(new ApiError(status, { reason }));
      };
      mockApi.post.mockImplementation(refuse);
      mockApi.delete.mockImplementation(refuse);
      await openSettings();
      if (action === "assign") {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.assign"),
          }),
        );
        fireEvent.change(await screen.findByRole("combobox"), {
          target: { value: PACK.id },
        });
        fireEvent.click(dialogSubmit());
      } else {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.remove"),
          }),
        );
        fireEvent.click(removeConfirm());
      }

      expect(await screen.findByText(t(key))).toBeInTheDocument();
      if (status === 404) {
        await waitFor(() =>
          expect(screen.queryByText(/My Texture Pack/)).toBeNull(),
        );
        if (action === "assign") expect(dialogSubmit()).toBeDisabled();
      }
    },
  );

  // The cache showed the server released when the API found it assigned: the
  // toast names the release, not stopping the server.
  it.each([
    ["assign", null],
    ["unassign", ASSIGNMENT],
  ] as const)(
    "toasts the release reason for %s on a 409 server_assigned",
    async (action, assignment) => {
      routeGet({ assignment });
      const refused = new ApiError(409, { reason: "server_assigned" });
      if (action === "assign") {
        mockApi.post.mockRejectedValue(refused);
      } else {
        mockApi.delete.mockRejectedValue(refused);
      }
      await openSettings();

      if (action === "assign") {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.assign"),
          }),
        );
        const select = await screen.findByRole("combobox");
        fireEvent.change(select, { target: { value: PACK.id } });
        fireEvent.click(dialogSubmit());
      } else {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("serverDetail.resourcePack.remove"),
          }),
        );
        fireEvent.click(removeConfirm());
      }

      expect(
        (await screen.findByText(t("common.serverAssigned"))).closest(".toast"),
      ).not.toBeNull();
    },
  );
});

describe("ServerResourcePackSection — version < 1.17 option wiring", () => {
  it("hides option controls in the assign dialog", async () => {
    routeGet({ srv: { mc_version: "1.16.4" }, assignment: null });
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.assign"),
      }),
    );

    const select = await screen.findByRole("combobox");
    expect(select).toBeInTheDocument();

    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    const dialog = screen.getByRole("dialog");
    expect(dialog.querySelector('input[type="text"]')).not.toBeInTheDocument();
  });

  it("forces safe defaults when editing an existing assignment on < 1.17", async () => {
    routeGet({
      srv: { mc_version: "1.16.4" },
      assignment: {
        ...ASSIGNMENT,
        require_resource_pack: true,
        resource_pack_prompt: "Hello",
      },
    });
    mockApi.post.mockResolvedValue(ASSIGNMENT);
    await openSettings();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("serverDetail.resourcePack.change"),
      }),
    );

    const select = await screen.findByRole("combobox");
    fireEvent.change(select, { target: { value: PACK.id } });
    fireEvent.click(dialogSubmit());

    // Even though the existing assignment had require=true and prompt="Hello",
    // the mutation must send safe defaults because the server is < 1.17.
    await waitFor(() =>
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/servers/${SID}/resource-pack`,
        {
          body: JSON.stringify({
            resource_pack_id: PACK.id,
            require_resource_pack: false,
            resource_pack_prompt: null,
          }),
        },
      ),
    );
  });
});
