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

function member(over: Record<string, unknown> = {}) {
  return {
    membership_id: "m1",
    user_id: "u1",
    username: "alice",
    roles: [],
    ...over,
  };
}

function server(over: Record<string, unknown> = {}) {
  return { id: "s1", name: "survival", ...over };
}

function grant(over: Record<string, unknown> = {}) {
  return {
    id: "g1",
    user_id: "u1",
    resource_type: "server",
    resource_id: "s1",
    permissions: ["server:start"],
    ...over,
  };
}

// The grants list endpoint may carry a `?user_id=` filter, so match on the path
// prefix and keep the full path for the test.
let lastGrantsPath = "";
function routeGet(opts: {
  members?: unknown[];
  servers?: unknown[];
  grants?: unknown[];
}) {
  lastGrantsPath = "";
  mockApi.get.mockImplementation((path: string) => {
    if (path === `/api/communities/${CID}/members`) {
      return Promise.resolve(opts.members ?? []);
    }
    if (path === `/api/communities/${CID}/servers`) {
      return Promise.resolve(opts.servers ?? []);
    }
    if (path.startsWith(`/api/communities/${CID}/grants`)) {
      lastGrantsPath = path;
      return Promise.resolve(opts.grants ?? []);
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

async function openGrants() {
  await screen.findAllByText("Sakura");
  fireEvent.click(
    screen.getByRole("tab", { name: t("communitySettings.tab.grants") }),
  );
}

function grantReads() {
  return mockApi.get.mock.calls.filter(([path]) =>
    String(path).startsWith(`/api/communities/${CID}/grants`),
  ).length;
}

describe("CommunityGrantsTab", () => {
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

  it("lists grants with member, server, and permission codes", async () => {
    routeGet({
      members: [member({ username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [grant({ permissions: ["server:start", "file:read"] })],
    });
    renderPage();
    await openGrants();

    // "alice" appears both in the member filter and the grant row.
    expect((await screen.findAllByText("alice")).length).toBeGreaterThan(0);
    expect(screen.getByText("survival")).toBeInTheDocument();
    expect(screen.getByText("server:start")).toBeInTheDocument();
    expect(screen.getByText("file:read")).toBeInTheDocument();
  });

  it("shows the empty state when there are no grants", async () => {
    routeGet({ members: [member()], servers: [server()], grants: [] });
    renderPage();
    await openGrants();

    expect(
      await screen.findByText(t("communitySettings.grants.empty")),
    ).toBeInTheDocument();
  });

  it("filters the grants list by member with a ?user_id= request", async () => {
    routeGet({
      members: [
        member({ user_id: "u1", username: "alice" }),
        member({ membership_id: "m2", user_id: "u2", username: "bob" }),
      ],
      servers: [server()],
      grants: [grant()],
    });
    renderPage();
    await openGrants();

    await screen.findAllByText("alice");
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.filterLabel")),
      { target: { value: "u2" } },
    );

    await waitFor(() => {
      expect(lastGrantsPath).toBe(`/api/communities/${CID}/grants?user_id=u2`);
    });
  });

  it("falls back to all members once the member it filters by has left (#5672)", async () => {
    const alice = member({ user_id: "u1", username: "alice" });
    const bob = member({ user_id: "u2", username: "bob" });
    routeGet({ members: [alice, bob], servers: [server()], grants: [] });
    const { queryClient } = renderPage();
    await openGrants();
    const filter = await screen.findByLabelText(
      t("communitySettings.grants.filterLabel"),
    );
    fireEvent.change(filter, { target: { value: "u2" } });
    await waitFor(() => expect(lastGrantsPath).toContain("user_id=u2"));

    routeGet({ members: [alice], servers: [server()], grants: [grant()] });
    await act(() =>
      queryClient.invalidateQueries({ queryKey: ["communities", CID] }),
    );

    await waitFor(() =>
      expect(lastGrantsPath).toBe(`/api/communities/${CID}/grants`),
    );
    expect(
      screen.getByLabelText(t("communitySettings.grants.filterLabel")),
    ).toHaveValue("");
    expect(await screen.findByRole("cell", { name: "alice" })).toBeVisible();
  });

  it("creates a grant with a POST carrying the chosen member, server, and codes", async () => {
    routeGet({
      members: [member({ user_id: "u1", username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [],
    });
    mockApi.post.mockResolvedValue(grant());
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.memberLabel")),
      { target: { value: "u1" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.serverLabel")),
      { target: { value: "s1" } },
    );
    fireEvent.click(screen.getByLabelText("server:start"));
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.createSubmit"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/grants`,
        {
          body: JSON.stringify({
            user_id: "u1",
            resource_type: "server",
            resource_id: "s1",
            permissions: ["server:start"],
          }),
        },
      );
    });
  });

  it("announces an incomplete grant and ties the error to what is missing (#5873)", async () => {
    routeGet({
      members: [member({ user_id: "u1", username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [grant()],
    });
    renderPage();
    await openGrants();
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );
    const memberSelect = screen.getByLabelText(
      t("communitySettings.grants.memberLabel"),
    );
    fireEvent.change(memberSelect, { target: { value: "u1" } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.createSubmit"),
      }),
    );

    const message = t("communitySettings.grants.createIncomplete");
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    for (const missing of [
      screen.getByLabelText(t("communitySettings.grants.serverLabel")),
      screen.getByLabelText("server:stop"),
    ]) {
      expect(missing).toBeInvalid();
      expect(missing).toHaveAccessibleDescription(message);
    }
    expect(memberSelect).toBeValid();
  });

  it("surfaces a 409 grant_exists on create as an inline message", async () => {
    routeGet({
      members: [member({ user_id: "u1", username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [grant()],
    });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "grant_exists" }),
    );
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.memberLabel")),
      { target: { value: "u1" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.serverLabel")),
      { target: { value: "s1" } },
    );
    fireEvent.click(screen.getByLabelText("server:stop"));
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.createSubmit"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.grants.errGrantExists")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("communitySettings.grants.createError")),
    ).not.toBeInTheDocument();
  });

  it("says that the member or the server is gone and stops offering both (#5731)", async () => {
    routeGet({
      members: [member({ user_id: "u1", username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [grant()],
    });
    mockApi.post.mockImplementation(() => {
      routeGet({ members: [], servers: [], grants: [] });
      return Promise.reject(new ApiError(404, { reason: "not_found" }));
    });
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.memberLabel")),
      { target: { value: "u1" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.serverLabel")),
      { target: { value: "s1" } },
    );
    fireEvent.click(screen.getByLabelText("server:stop"));
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.createSubmit"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.grants.targetGone")),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    // The grant they already had is gone with them.
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: t("communitySettings.grants.revoke"),
        }),
      ).toBeNull(),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );
    await waitFor(() => {
      expect(screen.queryByRole("option", { name: "alice" })).toBeNull();
      expect(screen.queryByRole("option", { name: "survival" })).toBeNull();
    });
  });

  it("keeps the dialog open when the grant holds permissions the caller lacks", async () => {
    routeGet({
      members: [member({ user_id: "u1", username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
    });
    mockApi.post.mockRejectedValue(
      new ApiError(403, {
        reason: "permission_ceiling",
        permissions: ["server:stop"],
      }),
    );
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.memberLabel")),
      { target: { value: "u1" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.serverLabel")),
      { target: { value: "s1" } },
    );
    fireEvent.click(screen.getByLabelText("server:stop"));
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.createSubmit"),
      }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("server:stop");
    expect(screen.getByLabelText("server:stop")).toBeChecked();
  });

  it("only offers server/file/backup/plugin/schedule permission codes in the create picker", async () => {
    routeGet({
      members: [member()],
      servers: [server()],
      grants: [],
    });
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    );

    expect(screen.getByLabelText("server:start")).toBeInTheDocument();
    expect(screen.getByLabelText("file:read")).toBeInTheDocument();
    expect(screen.getByLabelText("backup:create")).toBeInTheDocument();
    expect(screen.getByLabelText("plugin:manage")).toBeInTheDocument();
    expect(screen.getByLabelText("schedule:manage")).toBeInTheDocument();
    expect(screen.queryByLabelText("member:add")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("role:manage")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("grant:manage")).not.toBeInTheDocument();
  });

  it("revokes a grant after the typed confirm, with a DELETE", async () => {
    routeGet({
      members: [member()],
      servers: [server()],
      grants: [grant({ id: "g1" })],
    });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.revoke"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.revokeConfirm"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/grants/g1`,
      );
    });
  });

  it("leaves the create dialog opened next, and its picks, as they were at a cancelled create's answer", async () => {
    routeGet({
      members: [
        member({ user_id: "u1", username: "alice" }),
        member({ membership_id: "m2", user_id: "u2", username: "bob" }),
      ],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [],
    });
    let answer = () => {};
    mockApi.post.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(grant());
      }),
    );
    renderPage();
    await openGrants();
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.grants.create"),
        }),
      );
    const memberPick = () =>
      screen.getByLabelText(t("communitySettings.grants.memberLabel"));
    await open();
    fireEvent.change(memberPick(), { target: { value: "u1" } });
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.grants.serverLabel")),
      { target: { value: "s1" } },
    );
    fireEvent.click(screen.getByLabelText("server:start"));
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.createSubmit"),
      }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await open();
    fireEvent.change(memberPick(), { target: { value: "u2" } });
    const reads = grantReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.grants.created")),
    ).toBeInTheDocument();
    await waitFor(() => expect(grantReads()).toBeGreaterThan(reads));
    expect(memberPick()).toHaveValue("u2");
  });

  it("leaves the revoke dialog opened next as it was at a cancelled revoke's answer", async () => {
    routeGet({
      members: [member()],
      servers: [server()],
      grants: [grant({ id: "g1" }), grant({ id: "g2", resource_id: "s2" })],
    });
    let answer = () => {};
    mockApi.delete.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(undefined);
      }),
    );
    renderPage();
    await openGrants();
    const revokes = await screen.findAllByRole("button", {
      name: t("communitySettings.grants.revoke"),
    });
    fireEvent.click(revokes[0]);
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.revokeConfirm"),
      }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(revokes[1]);
    const reads = grantReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.grants.revoked")),
    ).toBeInTheDocument();
    await waitFor(() => expect(grantReads()).toBeGreaterThan(reads));
    expect(
      screen.getByText(t("communitySettings.grants.revokeDialogBody")),
    ).toBeInTheDocument();
  });

  it("says that a grant someone else revoked is gone, and drops its row (#5670)", async () => {
    routeGet({ members: [member()], servers: [server()], grants: [grant()] });
    mockApi.delete.mockRejectedValue(
      new ApiError(404, { reason: "not_found" }),
    );
    renderPage();
    await openGrants();
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.revoke"),
      }),
    );
    routeGet({ members: [member()], servers: [server()], grants: [] });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.revokeConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.grants.gone")),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(t("communitySettings.grants.empty")),
    ).toBeInTheDocument();
  });

  it("hides create/revoke controls without grant:manage", async () => {
    mockCan = (code: string) => code !== "grant:manage";
    routeGet({
      members: [member()],
      servers: [server()],
      grants: [grant()],
    });
    renderPage();
    await openGrants();

    await screen.findAllByText("alice");
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.grants.create"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.grants.revoke"),
      }),
    ).not.toBeInTheDocument();
  });

  it("shows the denied notice when grant:read is absent", async () => {
    mockCan = (code: string) => code !== "grant:read";
    routeGet({ members: [], servers: [], grants: [] });
    renderPage();
    await openGrants();

    expect(
      await screen.findByText(t("permissions.denied")),
    ).toBeInTheDocument();
  });

  it("degrades a 403 on the secondary member/server reads to raw-id rows without failing the tab", async () => {
    // The caller holds grant:read but not member:read / server:read: the label
    // reads answer 403 and must degrade to raw ids, not collapse the tab.
    mockApi.get.mockImplementation((path: string) => {
      if (path === `/api/communities/${CID}/members`) {
        return Promise.reject(
          new ApiError(403, { reason: "forbidden", permission: "member:read" }),
        );
      }
      if (path === `/api/communities/${CID}/servers`) {
        return Promise.reject(
          new ApiError(403, { reason: "forbidden", permission: "server:read" }),
        );
      }
      if (path.startsWith(`/api/communities/${CID}/grants`)) {
        return Promise.resolve([grant({ user_id: "u9", resource_id: "s9" })]);
      }
      return Promise.resolve(community());
    });
    renderPage();
    await openGrants();

    expect(await screen.findByText("u9")).toBeInTheDocument();
    expect(screen.getByText("s9")).toBeInTheDocument();
    expect(
      screen.queryByText(t("communitySettings.grants.loadError")),
    ).not.toBeInTheDocument();
  });

  it("still fails the tab when the primary grants read 403s", async () => {
    mockApi.get.mockImplementation((path: string) => {
      if (path === `/api/communities/${CID}/members`) {
        return Promise.resolve([member()]);
      }
      if (path === `/api/communities/${CID}/servers`) {
        return Promise.resolve([server()]);
      }
      if (path.startsWith(`/api/communities/${CID}/grants`)) {
        return Promise.reject(
          new ApiError(403, { reason: "forbidden", permission: "grant:read" }),
        );
      }
      return Promise.resolve(community());
    });
    renderPage();
    await openGrants();

    expect(
      await screen.findByText(t("communitySettings.grants.loadError")),
    ).toBeInTheDocument();
  });

  it("does not swallow a non-403 error on a secondary read", async () => {
    // A 500 on a label read is an outage, not an authorization gap, so it must
    // show the tab's error.
    mockApi.get.mockImplementation((path: string) => {
      if (path === `/api/communities/${CID}/members`) {
        return Promise.reject(new ApiError(500, { reason: "internal_error" }));
      }
      if (path === `/api/communities/${CID}/servers`) {
        return Promise.resolve([server()]);
      }
      if (path.startsWith(`/api/communities/${CID}/grants`)) {
        return Promise.resolve([grant()]);
      }
      return Promise.resolve(community());
    });
    renderPage();
    await openGrants();

    expect(
      await screen.findByText(t("communitySettings.grants.loadError")),
    ).toBeInTheDocument();
  });

  it("shows resolved labels when the caller holds the secondary gates", async () => {
    routeGet({
      members: [member({ user_id: "u1", username: "alice" })],
      servers: [server({ id: "s1", name: "survival" })],
      grants: [grant({ user_id: "u1", resource_id: "s1" })],
    });
    renderPage();
    await openGrants();

    expect((await screen.findAllByText("alice")).length).toBeGreaterThan(0);
    expect(screen.getByText("survival")).toBeInTheDocument();
    // The resolved names are shown, not the raw ids.
    expect(screen.queryByText("u1")).not.toBeInTheDocument();
    expect(screen.queryByText("s1")).not.toBeInTheDocument();
  });

  it("403 on servers label in grants tab does not poison the shared servers cache (#791)", async () => {
    // The grants tab reads servers under a key of its own, so its 403→[]
    // fallback does not write [] into the shared ["communities", cid,
    // "servers"] key that the Groups tab and the Dashboard read.
    let groupsTabServersCallCount = 0;
    mockApi.get.mockImplementation((path: string) => {
      if (path === `/api/communities/${CID}/members`) {
        return Promise.resolve([member()]);
      }
      if (path === `/api/communities/${CID}/servers`) {
        groupsTabServersCallCount++;
        if (groupsTabServersCallCount === 1) {
          // The first call is the grants tab's.
          return Promise.reject(
            new ApiError(403, {
              reason: "forbidden",
              permission: "server:read",
            }),
          );
        }
        return Promise.resolve([server({ id: "s1", name: "survival" })]);
      }
      if (path.startsWith(`/api/communities/${CID}/grants`)) {
        return Promise.resolve([grant()]);
      }
      if (path.startsWith(`/api/communities/${CID}/groups`)) {
        return Promise.resolve([]);
      }
      return Promise.resolve(community());
    });
    renderPage();
    await openGrants();

    // The grants tab renders with raw ids.
    await screen.findAllByText(t("communitySettings.grants.colMember"));

    fireEvent.click(
      screen.getByRole("tab", { name: t("communitySettings.tab.groups") }),
    );

    expect(
      await screen.findByText(t("communitySettings.groups.heading")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("communitySettings.grants.loadError")),
    ).not.toBeInTheDocument();
  });

  it("routes a 403 on revoke through onForbidden (named-permission toast)", async () => {
    routeGet({
      members: [member()],
      servers: [server()],
      grants: [grant({ id: "g1" })],
    });
    mockApi.delete.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "grant:manage" }),
    );
    renderPage();
    await openGrants();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.grants.revoke"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.grants.revokeConfirm"),
      }),
    );

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "grant:manage" }),
      ),
    ).toBeInTheDocument();
  });
});
