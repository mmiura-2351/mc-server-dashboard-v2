import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { attachmentsKeys } from "../api/communityQueryKeys.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { CommunitySettingsPage } from "./CommunitySettingsPage.tsx";

const CID = "c1";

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
const setCommunityId = vi.fn();
vi.mock("../permissions/ActiveCommunityProvider.tsx", () => ({
  useActiveCommunity: () => ({
    communityId: CID,
    setCommunityId,
    communities: [{ id: CID, name: "Sakura" }],
  }),
}));
vi.mock("../permissions/useCan.ts", () => ({
  usePermissions: () => ({ status: "loaded", can: mockCan }),
}));

function community() {
  return { id: CID, name: "Sakura" };
}

function group(over: Record<string, unknown> = {}) {
  return {
    id: "g1",
    community_id: CID,
    name: "Admins",
    kind: "op",
    players: [],
    ...over,
  };
}

function server(over: Record<string, unknown> = {}) {
  return { id: "s1", name: "Survival", ...over };
}

function routeGet(opts: {
  groups?: unknown[];
  servers?: unknown[] | (() => Promise<unknown>);
  groupServers?: string[];
  lookup?: () => Promise<unknown>;
}) {
  mockApi.get.mockImplementation((path: string) => {
    if (path.includes("/player-profiles/")) {
      return opts.lookup?.() ?? Promise.reject(new Error("unrouted lookup"));
    }
    if (path === `/api/communities/${CID}/groups`) {
      return Promise.resolve(opts.groups ?? []);
    }
    if (path === `/api/communities/${CID}/servers`) {
      return typeof opts.servers === "function"
        ? opts.servers()
        : Promise.resolve(opts.servers ?? []);
    }
    if (/\/groups\/[^/]+\/servers$/.test(path)) {
      return Promise.resolve(opts.groupServers ?? []);
    }
    return Promise.resolve(community());
  });
}

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <MemoryRouter initialEntries={[`/communities/${CID}/settings`]}>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <Routes>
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

async function openGroupsTab() {
  await screen.findAllByText("Sakura");
  fireEvent.click(
    screen.getByRole("tab", { name: t("communitySettings.tab.groups") }),
  );
}

// Expand the only group and return its add-player inputs.
async function openAddPlayerForm() {
  fireEvent.click(
    await screen.findByRole("button", {
      name: t("communitySettings.groups.expand"),
    }),
  );
  return {
    uuid: screen.getByLabelText(t("communitySettings.groups.uuidLabel")),
    username: screen.getByLabelText(
      t("communitySettings.groups.usernameLabel"),
    ),
  };
}

const JEB_UUID = "853c80ef-3c37-49fd-aa49-938b674adae6";

function groupReads() {
  return mockApi.get.mock.calls.filter(
    ([path]) => path === `/api/communities/${CID}/groups`,
  ).length;
}

describe("CommunityGroupsTab", () => {
  beforeEach(() => {
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    mockApi.post.mockReset();
    mockApi.patch.mockReset();
    mockApi.put.mockReset();
    mockApi.delete.mockReset();
    mockCan = () => true;
    setCommunityId.mockReset();
  });
  afterEach(() => vi.clearAllMocks());

  it("lists groups with kind badges", async () => {
    routeGet({
      groups: [
        group({ id: "g1", name: "Admins", kind: "op" }),
        group({ id: "g2", name: "Friends", kind: "whitelist" }),
      ],
    });
    renderPage();
    await openGroupsTab();

    expect(await screen.findByText("Admins")).toBeInTheDocument();
    expect(screen.getByText("Friends")).toBeInTheDocument();
    expect(
      screen.getByText(t("communitySettings.groups.kind.op")),
    ).toBeInTheDocument();
    expect(
      screen.getByText(t("communitySettings.groups.kind.whitelist")),
    ).toBeInTheDocument();
  });

  it("shows the empty state when there are no groups", async () => {
    routeGet({ groups: [] });
    renderPage();
    await openGroupsTab();

    expect(
      await screen.findByText(t("communitySettings.groups.empty")),
    ).toBeInTheDocument();
  });

  it("creates a group with a POST carrying {name, kind}", async () => {
    routeGet({ groups: [] });
    mockApi.post.mockResolvedValue(group());
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.create"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.nameLabel")),
      { target: { value: "Mods" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.kindLabel")),
      { target: { value: "whitelist" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.createSubmit"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups`,
        {
          body: JSON.stringify({ name: "Mods", kind: "whitelist" }),
        },
      );
    });
  });

  it("renames a group with a PATCH carrying {name}", async () => {
    routeGet({ groups: [group({ name: "Admins" })] });
    mockApi.patch.mockResolvedValue(group({ name: "Owners" }));
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.rename"),
      }),
    );
    const input = screen.getByLabelText(
      t("communitySettings.groups.nameLabel"),
    );
    fireEvent.change(input, { target: { value: "Owners" } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.renameSubmit"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.patch).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1`,
        { body: JSON.stringify({ name: "Owners" }) },
      );
    });
  });

  it("deletes a group after the typed confirm, with a DELETE", async () => {
    routeGet({ groups: [group({ name: "Admins" })] });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.delete"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.deleteConfirm"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1`,
      );
    });
  });

  it("leaves the create dialog opened next, and its name, as they were at a cancelled create's answer", async () => {
    routeGet({ groups: [] });
    let answer = () => {};
    mockApi.post.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(group({ name: "Mods" }));
      }),
    );
    renderPage();
    await openGroupsTab();
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.groups.create"),
        }),
      );
    const name = () =>
      screen.getByLabelText(t("communitySettings.groups.nameLabel"));
    await open();
    fireEvent.change(name(), { target: { value: "Mods" } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.createSubmit"),
      }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await open();
    fireEvent.change(name(), { target: { value: "Builders" } });
    const reads = groupReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.groups.created")),
    ).toBeInTheDocument();
    await waitFor(() => expect(groupReads()).toBeGreaterThan(reads));
    expect(name()).toHaveValue("Builders");
  });

  it("leaves the rename dialog opened next, and its name, as they were at a cancelled rename's answer", async () => {
    routeGet({
      groups: [group({ name: "Admins" }), group({ id: "g2", name: "Guests" })],
    });
    let answer = () => {};
    mockApi.patch.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(group({ name: "Owners" }));
      }),
    );
    renderPage();
    await openGroupsTab();
    const renames = await screen.findAllByRole("button", {
      name: t("communitySettings.groups.rename"),
    });
    const name = () =>
      screen.getByLabelText(t("communitySettings.groups.nameLabel"));
    fireEvent.click(renames[0]);
    fireEvent.change(name(), { target: { value: "Owners" } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.renameSubmit"),
      }),
    );
    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(renames[1]);
    fireEvent.change(name(), { target: { value: "Visitors" } });
    const reads = groupReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.groups.renamed")),
    ).toBeInTheDocument();
    await waitFor(() => expect(groupReads()).toBeGreaterThan(reads));
    expect(name()).toHaveValue("Visitors");
  });

  it("leaves the delete dialog opened next as it was at a cancelled delete's answer", async () => {
    routeGet({
      groups: [group({ name: "Admins" }), group({ id: "g2", name: "Guests" })],
    });
    let answer = () => {};
    mockApi.delete.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(undefined);
      }),
    );
    renderPage();
    await openGroupsTab();
    const deletes = await screen.findAllByRole("button", {
      name: t("communitySettings.groups.delete"),
    });
    fireEvent.click(deletes[0]);
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.deleteConfirm"),
      }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(deletes[1]);
    const reads = groupReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.groups.deleted")),
    ).toBeInTheDocument();
    await waitFor(() => expect(groupReads()).toBeGreaterThan(reads));
    expect(
      screen.getByText(t("communitySettings.groups.deleteDialogBody")),
    ).toBeInTheDocument();
  });

  it("adds a player with a POST carrying {uuid, username}", async () => {
    routeGet({ groups: [group({ players: [] })], groupServers: [] });
    mockApi.post.mockResolvedValue(group());
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.uuidLabel")),
      { target: { value: "uuid-1" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.usernameLabel")),
      { target: { value: "steve" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.addPlayer"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1/players`,
        { body: JSON.stringify({ uuid: "uuid-1", username: "steve" }) },
      );
    });
  });

  it.each([
    {
      action: "create",
      open: "communitySettings.groups.create",
      submit: "communitySettings.groups.createSubmit",
      status: 409,
      reason: "group_name_exists",
      message: "communitySettings.groups.errNameTaken",
    },
    {
      action: "rename",
      open: "communitySettings.groups.rename",
      submit: "communitySettings.groups.renameSubmit",
      status: 409,
      reason: "group_name_exists",
      message: "communitySettings.groups.errNameTaken",
    },
    {
      action: "create",
      open: "communitySettings.groups.create",
      submit: "communitySettings.groups.createSubmit",
      status: 422,
      reason: "invalid_group_name",
      message: "communitySettings.groups.errInvalidName",
    },
    {
      action: "rename",
      open: "communitySettings.groups.rename",
      submit: "communitySettings.groups.renameSubmit",
      status: 422,
      reason: "invalid_group_name",
      message: "communitySettings.groups.errInvalidName",
    },
  ] as const)(
    "surfaces a $status $reason on $action as an inline message",
    async ({ open, submit, status, reason, message }) => {
      routeGet({ groups: [group({ name: "Admins" })] });
      const refusal = new ApiError(status, { reason });
      mockApi.post.mockRejectedValue(refusal);
      mockApi.patch.mockRejectedValue(refusal);
      renderPage();
      await openGroupsTab();

      fireEvent.click(await screen.findByRole("button", { name: t(open) }));
      fireEvent.change(
        screen.getByLabelText(t("communitySettings.groups.nameLabel")),
        { target: { value: "Mods" } },
      );
      fireEvent.click(screen.getByRole("button", { name: t(submit) }));

      expect(await screen.findByText(t(message))).toBeInTheDocument();
      expect(
        screen.queryByText(t("communitySettings.groups.error")),
      ).not.toBeInTheDocument();
    },
  );

  it("surfaces a 422 invalid_player on add player as an inline message", async () => {
    routeGet({ groups: [group({ players: [] })], groupServers: [] });
    mockApi.post.mockRejectedValue(
      new ApiError(422, { reason: "invalid_player" }),
    );
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.uuidLabel")),
      { target: { value: "not-a-uuid" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.usernameLabel")),
      { target: { value: "steve" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.addPlayer"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.groups.errInvalidPlayer")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("communitySettings.groups.error")),
    ).not.toBeInTheDocument();
  });

  it("looks a username up, fills the UUID and the account's spelling, and adds that pair", async () => {
    routeGet({
      groups: [group({ players: [] })],
      groupServers: [],
      lookup: () => Promise.resolve({ uuid: JEB_UUID, username: "jeb_" }),
    });
    mockApi.post.mockResolvedValue(group());
    renderPage();
    await openGroupsTab();
    const { uuid, username } = await openAddPlayerForm();

    fireEvent.change(username, { target: { value: " JEB_ " } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.lookUp"),
      }),
    );

    await waitFor(() => expect(uuid).toHaveValue(JEB_UUID));
    expect(mockApi.get).toHaveBeenCalledWith(
      `/api/communities/${CID}/player-profiles/JEB_`,
    );
    expect(username).toHaveValue("jeb_");

    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.addPlayer"),
      }),
    );
    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1/players`,
        { body: JSON.stringify({ uuid: JEB_UUID, username: "jeb_" }) },
      );
    });
  });

  it("clears the looked-up UUID when the username is edited", async () => {
    routeGet({
      groups: [group({ players: [] })],
      groupServers: [],
      lookup: () => Promise.resolve({ uuid: JEB_UUID, username: "jeb_" }),
    });
    renderPage();
    await openGroupsTab();
    const { uuid, username } = await openAddPlayerForm();

    fireEvent.change(username, { target: { value: "jeb_" } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.lookUp"),
      }),
    );
    await waitFor(() => expect(uuid).toHaveValue(JEB_UUID));

    fireEvent.change(username, { target: { value: "jeb" } });
    expect(uuid).toHaveValue("");
  });

  it("drops a lookup answer for a name the user has since changed", async () => {
    let answer: (player: unknown) => void = () => {};
    routeGet({
      groups: [group({ players: [] })],
      groupServers: [],
      lookup: () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    });
    renderPage();
    await openGroupsTab();
    const { uuid, username } = await openAddPlayerForm();
    const lookUp = screen.getByRole("button", {
      name: t("communitySettings.groups.lookUp"),
    });

    fireEvent.change(username, { target: { value: "jeb" } });
    fireEvent.click(lookUp);
    await waitFor(() => expect(lookUp).toBeDisabled());
    fireEvent.change(username, { target: { value: "jeb_" } });
    answer({ uuid: JEB_UUID, username: "jeb" });

    await waitFor(() => expect(lookUp).toBeEnabled());
    expect(username).toHaveValue("jeb_");
    expect(uuid).toHaveValue("");
  });

  it("clears the looked-up UUID for an edit that lands before the answer renders", async () => {
    let answer: (player: unknown) => void = () => {};
    routeGet({
      groups: [group({ players: [] })],
      groupServers: [],
      lookup: () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    });
    renderPage();
    await openGroupsTab();
    const { uuid, username } = await openAddPlayerForm();
    const lookUp = screen.getByRole("button", {
      name: t("communitySettings.groups.lookUp"),
    });

    fireEvent.change(username, { target: { value: "jeb" } });
    fireEvent.click(lookUp);
    await waitFor(() => expect(lookUp).toBeDisabled());
    // Let the answer's callbacks run, but not the render they schedule (a
    // macrotask), and edit the name inside that window.
    answer({ uuid: JEB_UUID, username: "jeb" });
    for (let i = 0; i < 20; i += 1) {
      await Promise.resolve();
    }
    fireEvent.change(username, { target: { value: "jeb_" } });

    await waitFor(() => expect(lookUp).toBeEnabled());
    expect(username).toHaveValue("jeb_");
    expect(uuid).toHaveValue("");
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.addPlayer"),
      }),
    );
    expect(
      await screen.findByText(t("communitySettings.groups.playerFieldsEmpty")),
    ).toBeInTheDocument();
    expect(mockApi.post).not.toHaveBeenCalled();
  });

  it.each([
    {
      status: 404,
      reason: "player_not_found",
      message: "communitySettings.groups.errPlayerNotFound",
    },
    {
      status: 502,
      reason: "player_lookup_failed",
      message: "communitySettings.groups.errLookupFailed",
    },
  ] as const)(
    "shows its own message for a $status $reason lookup and keeps the fields as typed",
    async ({ status, reason, message }) => {
      routeGet({
        groups: [group({ players: [] })],
        groupServers: [],
        lookup: () => Promise.reject(new ApiError(status, { reason })),
      });
      renderPage();
      await openGroupsTab();
      const { uuid, username } = await openAddPlayerForm();

      fireEvent.change(uuid, { target: { value: "uuid-1" } });
      fireEvent.change(username, { target: { value: " jeb_ " } });
      fireEvent.click(
        screen.getByRole("button", {
          name: t("communitySettings.groups.lookUp"),
        }),
      );

      expect(await screen.findByText(t(message))).toBeInTheDocument();
      expect(uuid).toHaveValue("uuid-1");
      expect(username).toHaveValue(" jeb_ ");
    },
  );

  // `..` is a name apiPath cannot keep in its segment: encodeURIComponent
  // leaves dots alone, and the browser would resolve it to another route.
  it("sends no lookup for a name no Java account can have, and says so", async () => {
    routeGet({
      groups: [group({ players: [] })],
      groupServers: [],
      lookup: () => Promise.resolve({ uuid: JEB_UUID, username: "jeb_" }),
    });
    renderPage();
    await openGroupsTab();
    const { username } = await openAddPlayerForm();

    fireEvent.change(username, { target: { value: ".." } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.lookUp"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.groups.errPlayerNotFound")),
    ).toBeInTheDocument();
    expect(
      mockApi.get.mock.calls.some(([path]) =>
        String(path).includes("/player-profiles/"),
      ),
    ).toBe(false);
  });

  it.each(["delete", "rename", "add player", "remove player"] as const)(
    "says on %s that a group someone else deleted is gone, and drops its row (#5670)",
    async (action) => {
      const players = [{ uuid: JEB_UUID, username: "jeb_" }];
      routeGet({ groups: [group({ players })] });
      const gone = new ApiError(404, { reason: "not_found" });
      mockApi.delete.mockRejectedValue(gone);
      mockApi.patch.mockRejectedValue(gone);
      mockApi.post.mockRejectedValue(gone);
      renderPage();
      await openGroupsTab();
      const press = async (key: Parameters<typeof t>[0]) =>
        fireEvent.click(await screen.findByRole("button", { name: t(key) }));
      if (action === "delete") {
        await press("communitySettings.groups.delete");
        routeGet({ groups: [] });
        await press("communitySettings.groups.deleteConfirm");
      } else if (action === "rename") {
        await press("communitySettings.groups.rename");
        routeGet({ groups: [] });
        await press("communitySettings.groups.renameSubmit");
      } else if (action === "add player") {
        const form = await openAddPlayerForm();
        fireEvent.change(form.uuid, { target: { value: JEB_UUID } });
        fireEvent.change(form.username, { target: { value: "jeb_" } });
        routeGet({ groups: [] });
        await press("communitySettings.groups.addPlayer");
      } else {
        await press("communitySettings.groups.expand");
        await press("communitySettings.groups.removePlayer");
        routeGet({ groups: [] });
        await press("communitySettings.groups.removePlayerConfirm");
      }

      expect(
        await screen.findByText(t("communitySettings.groups.gone")),
      ).toBeInTheDocument();
      expect(
        await screen.findByText(t("communitySettings.groups.empty")),
      ).toBeInTheDocument();
    },
  );

  it("removes a player with a DELETE after confirmation dialog", async () => {
    routeGet({
      groups: [group({ players: [{ uuid: "uuid-1", username: "steve" }] })],
      groupServers: [],
    });
    mockApi.delete.mockResolvedValue(group());
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.removePlayer"),
      }),
    );

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.removePlayerConfirm"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1/players/uuid-1`,
      );
    });
  });

  // The Players tab renders group.players.length from the attachments
  // (server's-groups) projection, so an add/remove must invalidate that prefix
  // too, not only the groups list, or the count stays stale.
  it("invalidates the attachments prefix after adding a player", async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    routeGet({ groups: [group({ players: [] })], groupServers: [] });
    mockApi.post.mockResolvedValue(group());
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.uuidLabel")),
      { target: { value: "uuid-1" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.usernameLabel")),
      { target: { value: "steve" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.addPlayer"),
      }),
    );

    await waitFor(() => {
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: attachmentsKeys.all(CID),
      });
    });
  });

  it("invalidates the attachments prefix after removing a player", async () => {
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    routeGet({
      groups: [group({ players: [{ uuid: "uuid-1", username: "steve" }] })],
      groupServers: [],
    });
    mockApi.delete.mockResolvedValue(group());
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.removePlayer"),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.removePlayerConfirm"),
      }),
    );

    await waitFor(() => {
      expect(invalidate).toHaveBeenCalledWith({
        queryKey: attachmentsKeys.all(CID),
      });
    });
  });

  it("attaches a server with a PUT, filtering already-attached servers from the picker", async () => {
    routeGet({
      groups: [group()],
      servers: [
        server({ id: "s1", name: "Survival" }),
        server({ id: "s2", name: "Creative" }),
      ],
      groupServers: ["s1"],
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );

    // Survival is attached (it gets a Detach button once the per-group server
    // query resolves); Creative is then the only attach candidate.
    await screen.findByRole("button", {
      name: t("communitySettings.groups.detach"),
    });
    expect(screen.getByText("Creative")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", {
        name: t("communitySettings.groups.attach"),
      }),
    ).toHaveLength(1);

    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.attach"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1/servers/s2`,
      );
    });
  });

  it("detaches a server with a DELETE to the server route", async () => {
    routeGet({
      groups: [group()],
      servers: [server({ id: "s1", name: "Survival" })],
      groupServers: ["s1"],
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.detach"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/groups/g1/servers/s1`,
      );
    });
  });

  it.each([
    { act: "attach", groupServers: [], listed: "Survival" },
    { act: "detach", groupServers: ["s1", "s2"], listed: "Creative" },
  ] as const)(
    "shows an answered $act and frees the buttons before the list is read again (#5615)",
    async ({ act, groupServers, listed }) => {
      routeGet({
        groups: [group()],
        servers: [
          server({ id: "s1", name: "Survival" }),
          server({ id: "s2", name: "Creative" }),
        ],
        groupServers: [...groupServers],
      });
      mockApi.put.mockResolvedValue(undefined);
      mockApi.delete.mockResolvedValue(undefined);
      renderPage();
      await openGroupsTab();
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.groups.expand"),
        }),
      );
      const [first] = await screen.findAllByRole("button", {
        name: t(`communitySettings.groups.${act}`),
      });
      mockApi.get.mockImplementation(() => new Promise(() => {}));
      fireEvent.click(first);

      const detach = { name: t("communitySettings.groups.detach") };
      await waitFor(() =>
        expect(
          screen
            .getAllByRole("button", detach)
            .map((button) => button.closest("li")?.textContent),
        ).toEqual([expect.stringContaining(listed)]),
      );
      expect(screen.getByRole("button", detach)).toBeEnabled();
      expect(
        screen.getByRole("button", {
          name: t("communitySettings.groups.attach"),
        }),
      ).toBeEnabled();
    },
  );

  it("hides create/rename/delete and player/server mutations without group:manage", async () => {
    mockCan = (code: string) => code !== "group:manage";
    routeGet({
      groups: [group({ players: [{ uuid: "uuid-1", username: "steve" }] })],
      groupServers: ["s1"],
      servers: [server()],
    });
    renderPage();
    await openGroupsTab();

    await screen.findByText("Admins");
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.groups.create"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.groups.rename"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.groups.delete"),
      }),
    ).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.groups.removePlayer"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.groups.addPlayer"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.groups.lookUp"),
      }),
    ).not.toBeInTheDocument();
  });

  it.each([
    {
      why: "the member may not read it",
      can: (code: string) => code !== "server:read",
      message: "communitySettings.groups.attachNoRead",
    },
    {
      why: "the request fails",
      can: () => true,
      message: "communitySettings.groups.serversLoadError",
    },
  ] as const)(
    "does not say every server has the group when $why (#5434)",
    async ({ can, message }) => {
      mockCan = can;
      routeGet({
        groups: [group()],
        servers: () =>
          Promise.reject(new ApiError(403, { permission: "server:read" })),
      });
      renderPage();
      await openGroupsTab();

      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.groups.expand"),
        }),
      );
      expect(await screen.findByText(t(message))).toBeInTheDocument();
      expect(
        screen.queryByText(t("communitySettings.groups.attachEmpty")),
      ).not.toBeInTheDocument();
    },
  );

  // A member without group:manage has no picker to explain a missing name.
  it.each([
    {
      state: "loading",
      servers: () => new Promise<never>(() => {}),
      message: "communitySettings.groups.serversLoading",
    },
    {
      state: "failed",
      servers: () => Promise.reject(new ApiError(500, {})),
      message: "communitySettings.groups.serverNameLoadError",
    },
    {
      state: "loaded without it",
      servers: () => Promise.resolve([]),
      message: "communitySettings.groups.unknownServer",
    },
  ] as const)(
    "labels an attached server when the server list is $state (#5447)",
    async ({ servers, message }) => {
      mockCan = (code: string) =>
        code === "group:read" || code === "server:read";
      routeGet({ groups: [group()], groupServers: ["s1"], servers });
      const { queryClient } = renderPage();
      await openGroupsTab();

      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.groups.expand"),
        }),
      );
      // The card shows the loading text until the attached list's answer has
      // rendered, which a timer after the answer waits out.
      await waitFor(() =>
        expect(
          queryClient.getQueryData(attachmentsKeys.forGroup(CID, "g1")),
        ).toEqual(["s1"]),
      );
      await act(() => new Promise((resolve) => setTimeout(resolve)));
      expect(await screen.findByText(t(message))).toBeInTheDocument();
      if (message !== "communitySettings.groups.unknownServer") {
        expect(
          screen.queryByText(t("communitySettings.groups.unknownServer")),
        ).not.toBeInTheDocument();
      }
    },
  );

  it("calls an attached server unknown without server:read, though the dashboard's read of the list failed (#5447)", async () => {
    mockCan = (code: string) => code === "group:read";
    routeGet({ groups: [group()], groupServers: ["s1"] });
    const { queryClient } = renderPage();
    // The dashboard reads the same query for every member.
    await queryClient.prefetchQuery({
      queryKey: ["communities", CID, "servers"],
      queryFn: () => Promise.reject(new ApiError(403, {})),
    });
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    expect(
      await screen.findByText(t("communitySettings.groups.unknownServer")),
    ).toBeInTheDocument();
  });

  it("keeps the attached rows and the focus while a failed list is read again (#5447)", async () => {
    const servers = vi.fn(() => Promise.reject(new ApiError(500, {})));
    routeGet({ groups: [group()], groupServers: ["s1"], servers });
    const { queryClient } = renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    const failed = await screen.findByText(
      t("communitySettings.groups.serverNameLoadError"),
    );
    const detach = screen.getByRole("button", {
      name: t("communitySettings.groups.detach"),
    });
    detach.focus();

    servers.mockImplementation(() => new Promise<never>(() => {}));
    act(() => {
      queryClient.invalidateQueries({
        queryKey: ["communities", CID, "servers"],
      });
    });
    // The picker says that the list is being read again.
    await screen.findByText(t("communitySettings.groups.serversLoading"));
    expect(failed).toBeInTheDocument();
    expect(detach).toHaveFocus();
  });

  it("names the attached servers with server:read but without group:manage", async () => {
    mockCan = (code: string) => code === "group:read" || code === "server:read";
    routeGet({ groups: [group()], groupServers: ["s1"], servers: [server()] });
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.expand"),
      }),
    );
    expect(await screen.findByText("Survival")).toBeInTheDocument();
  });

  it("shows the denied notice when group:read is absent", async () => {
    mockCan = (code: string) => code !== "group:read";
    routeGet({ groups: [] });
    renderPage();
    await openGroupsTab();

    expect(
      await screen.findByText(t("permissions.denied")),
    ).toBeInTheDocument();
  });

  it("routes a 403 on create through onForbidden (named-permission toast)", async () => {
    routeGet({ groups: [] });
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "group:manage" }),
    );
    renderPage();
    await openGroupsTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.groups.create"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.groups.nameLabel")),
      { target: { value: "Mods" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.groups.createSubmit"),
      }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "group:manage" }),
      ),
    ).toBeInTheDocument();
  });
});
