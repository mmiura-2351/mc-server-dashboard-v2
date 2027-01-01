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
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import { COMMUNITY_PERMISSION_FAMILIES } from "../permissions/catalog.ts";
import type { Can } from "../permissions/useCan.ts";
import { CommunitySettingsPage } from "./CommunitySettingsPage.tsx";

const CID = "c1";

const ALL_CODES = COMMUNITY_PERMISSION_FAMILIES.flatMap(({ codes }) => codes);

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

function role(over: Record<string, unknown> = {}) {
  return {
    id: "r1",
    name: "Moderator",
    is_preset: false,
    permissions: [],
    ...over,
  };
}

function routeGet(roles: unknown[]) {
  mockApi.get.mockImplementation((path: string) => {
    if (path === `/api/communities/${CID}/roles`) {
      return Promise.resolve(roles);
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

async function openRolesTab() {
  await screen.findAllByText("Sakura");
  fireEvent.click(
    screen.getByRole("tab", { name: t("communitySettings.tab.roles") }),
  );
}

async function openEditor(roles: unknown[]) {
  routeGet(roles);
  renderPage();
  await openRolesTab();
  fireEvent.click(
    await screen.findByRole("button", {
      name: t("communitySettings.roles.create"),
    }),
  );
}

function roleReads() {
  return mockApi.get.mock.calls.filter(
    ([path]) => path === `/api/communities/${CID}/roles`,
  ).length;
}

describe("CommunityRolesTab", () => {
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

  it("lists roles and locks the preset Owner (no edit/delete)", async () => {
    routeGet([
      role({ id: "ro", name: "Owner", is_preset: true }),
      role({ id: "r1", name: "Moderator" }),
    ]);
    renderPage();
    await openRolesTab();

    const ownerRow = (await screen.findByText("Owner")).closest("tr");
    const modRow = screen.getByText("Moderator").closest("tr");
    if (ownerRow === null || modRow === null) {
      throw new Error("rows missing");
    }
    // Preset Owner shows the preset badge and offers no edit/delete affordances.
    expect(
      ownerRow.querySelector("button"),
      "preset role must have no action buttons",
    ).toBeNull();
    expect(modRow.querySelector("button")).not.toBeNull();
  });

  it("renders the full 35-code matrix grouped by family, derived from the catalog", async () => {
    await openEditor([]);

    // The catalog's size; update it when a code is added.
    const total = ALL_CODES.length;
    expect(total).toBe(35);
    const checkboxes = await screen.findAllByRole("checkbox");
    // One per code + one select-all per family.
    expect(checkboxes).toHaveLength(
      total + COMMUNITY_PERMISSION_FAMILIES.length,
    );

    for (const { family } of COMMUNITY_PERMISSION_FAMILIES) {
      expect(
        screen.getByLabelText(
          `${t("communitySettings.roles.selectAll")}: ${t(`communitySettings.roles.family.${family}`)}`,
        ),
      ).toBeInTheDocument();
    }
  });

  it("select-all toggles every code in its family", async () => {
    await openEditor([]);

    const serverFamily = COMMUNITY_PERMISSION_FAMILIES[0];
    const selectAll = await screen.findByLabelText(
      `${t("communitySettings.roles.selectAll")}: ${t(`communitySettings.roles.family.${serverFamily.family}`)}`,
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
      { target: { value: "Builder" } },
    );
    fireEvent.click(selectAll);
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalled();
    });
    const body = JSON.parse(mockApi.post.mock.calls[0][1].body);
    expect(new Set(body.permissions)).toEqual(new Set(serverFamily.codes));
  });

  it("creates a role with a POST carrying {name, permissions}", async () => {
    await openEditor([]);
    mockApi.post.mockResolvedValue(role());

    fireEvent.change(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
      { target: { value: "Builder" } },
    );
    fireEvent.click(screen.getByLabelText("server:read"));
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/roles`,
        {
          body: JSON.stringify({
            name: "Builder",
            permissions: ["server:read"],
          }),
        },
      );
    });
  });

  it("renames a role with a PATCH that leaves its permissions out", async () => {
    routeGet([
      role({ id: "r1", name: "Moderator", permissions: ["server:read"] }),
    ]);
    mockApi.patch.mockResolvedValue(role());
    renderPage();
    await openRolesTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.roles.edit"),
      }),
    );
    expect(
      (screen.getByLabelText("server:read") as HTMLInputElement).checked,
    ).toBe(true);
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
      { target: { value: "Mod2" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    await waitFor(() => {
      expect(mockApi.patch).toHaveBeenCalledWith(
        `/api/communities/${CID}/roles/r1`,
        { body: JSON.stringify({ name: "Mod2" }) },
      );
    });
  });

  // An unchanged name is left out, so a role stored with a name the rule
  // refuses can still have its permissions edited.
  it("leaves an unchanged name out of the PATCH", async () => {
    routeGet([
      role({ id: "r1", name: "Moderator", permissions: ["server:read"] }),
    ]);
    mockApi.patch.mockResolvedValue(role());
    renderPage();
    await openRolesTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.roles.edit"),
      }),
    );
    fireEvent.click(screen.getByLabelText("server:start"));
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    await waitFor(() => {
      expect(mockApi.patch).toHaveBeenCalledWith(
        `/api/communities/${CID}/roles/r1`,
        {
          body: JSON.stringify({
            permissions: ["server:read", "server:start"],
            expected_permissions: ["server:read"],
          }),
        },
      );
    });
  });

  it("says that someone else changed the role, and reads the list again", async () => {
    routeGet([
      role({ id: "r1", permissions: ["server:start", "server:delete"] }),
    ]);
    mockApi.patch.mockRejectedValue(
      new ApiError(409, { reason: "permissions_changed" }),
    );
    renderPage();
    await openRolesTab();

    const edit = await screen.findByRole("button", {
      name: t("communitySettings.roles.edit"),
    });
    fireEvent.click(edit);
    fireEvent.click(screen.getByLabelText("server:stop"));
    // Another user has removed server:delete.
    routeGet([role({ id: "r1", permissions: ["server:start"] })]);
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );
    expect(
      await screen.findByText(t("communitySettings.roles.errChanged")),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(edit);
    expect(screen.getByLabelText("server:start")).toBeChecked();
    expect(screen.getByLabelText("server:delete")).not.toBeChecked();
  });

  it("deletes a role after the typed confirm, with a DELETE", async () => {
    routeGet([role({ id: "r1", name: "Moderator" })]);
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openRolesTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.roles.delete"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.roles.deleteConfirm"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/roles/r1`,
      );
    });
  });

  it("leaves the editor opened next, and its name, as they were at a cancelled edit's answer", async () => {
    routeGet([
      role({ id: "r1", name: "Moderator" }),
      role({ id: "r2", name: "Builder" }),
    ]);
    let answer = () => {};
    mockApi.patch.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(role({ name: "Mods" }));
      }),
    );
    renderPage();
    await openRolesTab();
    const edits = await screen.findAllByRole("button", {
      name: t("communitySettings.roles.edit"),
    });
    const name = () =>
      screen.getByLabelText(t("communitySettings.roles.nameLabel"));
    fireEvent.click(edits[0]);
    fireEvent.change(name(), { target: { value: "Mods" } });
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );
    await waitFor(() => expect(mockApi.patch).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(edits[1]);
    fireEvent.change(name(), { target: { value: "Builders" } });
    const reads = roleReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.roles.updated")),
    ).toBeInTheDocument();
    await waitFor(() => expect(roleReads()).toBeGreaterThan(reads));
    expect(name()).toHaveValue("Builders");
  });

  it("leaves the delete dialog opened next as it was at a cancelled delete's answer", async () => {
    routeGet([
      role({ id: "r1", name: "Moderator" }),
      role({ id: "r2", name: "Builder" }),
    ]);
    let answer = () => {};
    mockApi.delete.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(undefined);
      }),
    );
    renderPage();
    await openRolesTab();
    const deletes = await screen.findAllByRole("button", {
      name: t("communitySettings.roles.delete"),
    });
    fireEvent.click(deletes[0]);
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.roles.deleteConfirm"),
      }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(deletes[1]);
    const reads = roleReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.roles.deleted")),
    ).toBeInTheDocument();
    await waitFor(() => expect(roleReads()).toBeGreaterThan(reads));
    expect(
      screen.getByText(t("communitySettings.roles.deleteDialogBody")),
    ).toBeInTheDocument();
  });

  it("surfaces a delete failure with a toast", async () => {
    routeGet([role({ id: "r1", name: "Moderator" })]);
    // The delete handler does not read the reason, so any failure does.
    mockApi.delete.mockRejectedValue(
      new ApiError(500, { reason: "internal_error" }),
    );
    renderPage();
    await openRolesTab();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.roles.delete"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.roles.deleteConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.roles.deleteError")),
    ).toBeInTheDocument();
  });

  it.each([
    {
      action: "delete",
      open: "communitySettings.roles.delete",
      submit: "communitySettings.roles.deleteConfirm",
    },
    {
      action: "edit",
      open: "communitySettings.roles.edit",
      submit: "communitySettings.roles.save",
    },
  ] as const)(
    "says on $action that a role someone else deleted is gone, and drops its row (#5670)",
    async ({ open, submit }) => {
      routeGet([role({ id: "r1", name: "Moderator" })]);
      const gone = new ApiError(404, { reason: "not_found" });
      mockApi.delete.mockRejectedValue(gone);
      mockApi.patch.mockRejectedValue(gone);
      renderPage();
      await openRolesTab();
      fireEvent.click(await screen.findByRole("button", { name: t(open) }));
      if (open === "communitySettings.roles.edit") {
        fireEvent.click(screen.getByLabelText("server:start"));
      }
      routeGet([]);
      fireEvent.click(screen.getByRole("button", { name: t(submit) }));

      expect(
        await screen.findByText(t("communitySettings.roles.gone")),
      ).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).toBeNull();
      await waitFor(() => expect(screen.queryByText("Moderator")).toBeNull());
    },
  );

  it("surfaces a 409 name_taken on create as an inline message", async () => {
    await openEditor([]);
    mockApi.post.mockRejectedValue(new ApiError(409, { reason: "name_taken" }));

    fireEvent.change(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
      { target: { value: "Moderator" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    expect(
      await screen.findByText(t("communitySettings.roles.errNameTaken")),
    ).toBeInTheDocument();
  });

  it("hides create/edit/delete controls without role:manage", async () => {
    mockCan = (code: string) => code !== "role:manage";
    routeGet([role({ id: "r1", name: "Moderator" })]);
    renderPage();
    await openRolesTab();

    await screen.findByText("Moderator");
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.roles.create"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.roles.edit"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.roles.delete"),
      }),
    ).not.toBeInTheDocument();
  });

  it("shows the denied notice when role:read is absent", async () => {
    mockCan = (code: string) => code !== "role:read";
    routeGet([]);
    renderPage();
    await openRolesTab();

    expect(
      await screen.findByText(t("permissions.denied")),
    ).toBeInTheDocument();
  });

  it("keeps the editor open when the role holds permissions the caller lacks", async () => {
    await openEditor([]);
    mockApi.post.mockRejectedValue(
      new ApiError(403, {
        reason: "permission_ceiling",
        permissions: ["server:start"],
      }),
    );

    fireEvent.change(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
      { target: { value: "Builder" } },
    );
    fireEvent.click(screen.getByLabelText("server:start"));
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("server:start");
    expect(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
    ).toHaveValue("Builder");
    expect(screen.getByLabelText("server:start")).toBeChecked();
  });

  it("routes a 403 on create through onForbidden (named-permission toast)", async () => {
    await openEditor([]);
    mockApi.post.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "role:manage" }),
    );

    fireEvent.change(
      screen.getByLabelText(t("communitySettings.roles.nameLabel")),
      { target: { value: "Builder" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("communitySettings.roles.save") }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "role:manage" }),
      ),
    ).toBeInTheDocument();
  });
});
