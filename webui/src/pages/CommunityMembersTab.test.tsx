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
import { capabilitiesKey } from "../permissions/capabilities.ts";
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
    roles: [{ id: "r0", name: "Owner" }],
    ...over,
  };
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

function routeGet(opts: { members?: unknown[]; roles?: unknown[] }) {
  mockApi.get.mockImplementation((path: string) => {
    if (path === `/api/communities/${CID}/members`) {
      return Promise.resolve(opts.members ?? []);
    }
    if (path === `/api/communities/${CID}/roles`) {
      return Promise.resolve(opts.roles ?? []);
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

async function awaitMembers() {
  await screen.findAllByText("Sakura");
}

function assignButton() {
  return screen.getByRole("button", {
    name: t("communitySettings.members.assignRole"),
  });
}

function unassignButton(roleName: string) {
  return screen.getByRole("button", {
    name: `${t("communitySettings.members.unassignRole")}: ${roleName}`,
  });
}

async function pickRoles(...names: string[]) {
  fireEvent.click(assignButton());
  for (const name of names) {
    fireEvent.click(await screen.findByRole("menuitemcheckbox", { name }));
  }
  fireEvent.click(
    screen.getByRole("menuitem", {
      name: t("communitySettings.members.applyRoles"),
    }),
  );
}

function memberReads() {
  return mockApi.get.mock.calls.filter(
    ([path]) => path === `/api/communities/${CID}/members`,
  ).length;
}

function requestCount() {
  return Object.values(mockApi).reduce((n, m) => n + m.mock.calls.length, 0);
}

describe("CommunityMembersTab", () => {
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

  it("lists members with their usernames and role chips", async () => {
    routeGet({
      members: [
        member({
          membership_id: "m1",
          username: "alice",
          roles: [{ id: "r0", name: "Owner" }],
        }),
        member({
          membership_id: "m2",
          user_id: "u2",
          username: "bob",
          roles: [{ id: "r1", name: "Moderator" }],
        }),
      ],
      roles: [role()],
    });
    renderPage();
    await awaitMembers();

    expect(await screen.findByText("alice")).toBeInTheDocument();
    expect(screen.getByText("bob")).toBeInTheDocument();
    expect(screen.getByText("Owner")).toBeInTheDocument();
    expect(screen.getByText("Moderator")).toBeInTheDocument();
  });

  it("shows the empty state when there are no members", async () => {
    routeGet({ members: [] });
    renderPage();
    await awaitMembers();

    expect(
      await screen.findByText(t("communitySettings.members.empty")),
    ).toBeInTheDocument();
  });

  it("adds a member by username with a POST carrying {username}", async () => {
    routeGet({ members: [], roles: [] });
    mockApi.post.mockResolvedValue({ membership_id: "m9", user_id: "u9" });
    renderPage();
    await awaitMembers();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.add"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.members.usernameLabel")),
      { target: { value: "carol" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.addSubmit"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        `/api/communities/${CID}/members`,
        {
          body: JSON.stringify({ username: "carol" }),
        },
      );
    });
  });

  it("leaves the add dialog opened next, and its name, as they were at a cancelled add's answer", async () => {
    routeGet({ members: [], roles: [] });
    let answer = () => {};
    mockApi.post.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve({ membership_id: "m9", user_id: "u9" });
      }),
    );
    renderPage();
    await awaitMembers();
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.members.add"),
        }),
      );
    const username = () =>
      screen.getByLabelText(t("communitySettings.members.usernameLabel"));
    await open();
    fireEvent.change(username(), { target: { value: "carol" } });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.addSubmit"),
      }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await open();
    fireEvent.change(username(), { target: { value: "dave" } });
    const reads = memberReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.members.added")),
    ).toBeInTheDocument();
    await waitFor(() => expect(memberReads()).toBeGreaterThan(reads));
    expect(username()).toHaveValue("dave");
  });

  it("surfaces a 422 user_not_found as an inline message", async () => {
    routeGet({ members: [], roles: [] });
    mockApi.post.mockRejectedValue(
      new ApiError(422, { reason: "user_not_found" }),
    );
    renderPage();
    await awaitMembers();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.add"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.members.usernameLabel")),
      { target: { value: "ghost" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.addSubmit"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.members.errUserNotFound")),
    ).toBeInTheDocument();
  });

  it("surfaces a 409 already_member as an inline message", async () => {
    routeGet({ members: [], roles: [] });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "already_member" }),
    );
    renderPage();
    await awaitMembers();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.add"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.members.usernameLabel")),
      { target: { value: "alice" } },
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.addSubmit"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.members.errAlreadyMember")),
    ).toBeInTheDocument();
  });

  it("assigns a role with a PUT of the whole set", async () => {
    routeGet({
      members: [member({ roles: [{ id: "r0", name: "Owner" }] })],
      roles: [role({ id: "r0", name: "Owner" }), role()],
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await awaitMembers();

    await screen.findByText("alice");
    await pickRoles("Moderator");

    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        `/api/communities/${CID}/members/u1/roles`,
        {
          body: JSON.stringify({
            role_ids: ["r0", "r1"],
            expected_role_ids: ["r0"],
          }),
        },
      );
    });
  });

  it("unassigns a role with a PUT of the set without it", async () => {
    routeGet({
      members: [member({ roles: [{ id: "r1", name: "Moderator" }] })],
      roles: [role({ id: "r1", name: "Moderator" })],
    });
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await awaitMembers();

    await screen.findByText("Moderator");
    fireEvent.click(unassignButton("Moderator"));

    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        `/api/communities/${CID}/members/u1/roles`,
        { body: JSON.stringify({ role_ids: [], expected_role_ids: ["r1"] }) },
      );
    });
  });

  it("reads the caller's permissions again after a change of their own roles (#5671)", async () => {
    routeGet({ members: [member()], roles: [role()] });
    const listed = mockApi.get.getMockImplementation();
    mockApi.get.mockImplementation((path: string) =>
      path === "/api/users/me"
        ? Promise.resolve({ id: "u1", username: "alice" })
        : listed?.(path),
    );
    mockApi.put.mockResolvedValue(undefined);
    const { queryClient } = renderPage();
    queryClient.setQueryData(capabilitiesKey(CID), {});
    await screen.findByText("Owner");
    fireEvent.click(unassignButton("Owner"));

    await waitFor(() =>
      expect(
        queryClient.getQueryState(capabilitiesKey(CID))?.isInvalidated,
      ).toBe(true),
    );
  });

  // A swap is one PUT, with no list read behind it.
  it("swaps roles with one request, shown before it is answered", async () => {
    routeGet({
      members: [member({ roles: [{ id: "r1", name: "Moderator" }] })],
      roles: [role(), role({ id: "r2", name: "Builder" })],
    });
    let answer = () => {};
    mockApi.put.mockReturnValue(
      new Promise<void>((resolve) => {
        answer = resolve;
      }),
    );
    renderPage();
    await awaitMembers();
    await screen.findByText("Moderator");
    const before = requestCount();

    await pickRoles("Moderator", "Builder");

    expect(
      await screen.findByText("Builder", { selector: ".chip" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Moderator")).not.toBeInTheDocument();
    expect(unassignButton("Builder")).toBeDisabled();
    answer();
    await waitFor(() => expect(unassignButton("Builder")).toBeEnabled());
    expect(requestCount() - before).toBe(1);
    expect(mockApi.put).toHaveBeenCalledWith(
      `/api/communities/${CID}/members/u1/roles`,
      {
        body: JSON.stringify({ role_ids: ["r2"], expected_role_ids: ["r1"] }),
      },
    );
  });

  it("rolls a refused change back, its controls free while the list refetches", async () => {
    routeGet({
      members: [member({ roles: [{ id: "r1", name: "Moderator" }] })],
      roles: [role(), role({ id: "r2", name: "Builder" })],
    });
    let refuse = () => {};
    mockApi.put.mockReturnValue(
      new Promise<void>((_resolve, reject) => {
        refuse = () => reject(new ApiError(409, { reason: "roles_changed" }));
      }),
    );
    const { queryClient } = renderPage();
    await awaitMembers();
    await screen.findByText("Moderator");

    await pickRoles("Moderator", "Builder");
    await screen.findByText("Builder", { selector: ".chip" });
    // The list read behind the refusal is not answered.
    mockApi.get.mockReturnValue(new Promise(() => {}));
    refuse();

    expect(
      await screen.findByText(t("communitySettings.members.roleError")),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Moderator", { selector: ".chip" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Builder")).not.toBeInTheDocument();
    await waitFor(() => expect(unassignButton("Moderator")).toBeEnabled());
    expect(assignButton()).toBeEnabled();
    expect(queryClient.isFetching()).toBe(1);
  });

  it("removes a member after the typed confirm, with a DELETE", async () => {
    routeGet({ members: [member({ username: "alice" })], roles: [] });
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await awaitMembers();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.remove"),
      }),
    );
    expect(
      screen.getByText(t("communitySettings.members.removeDialogBody")),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.removeConfirm"),
      }),
    );

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith(
        `/api/communities/${CID}/members/u1`,
      );
    });
  });

  it("leaves the remove dialog opened next as it was at a cancelled removal's answer", async () => {
    routeGet({
      members: [
        member({ username: "alice" }),
        member({ membership_id: "m2", user_id: "u2", username: "bob" }),
      ],
      roles: [],
    });
    let answer = () => {};
    mockApi.delete.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = () => resolve(undefined);
      }),
    );
    renderPage();
    await awaitMembers();
    const removes = await screen.findAllByRole("button", {
      name: t("communitySettings.members.remove"),
    });
    fireEvent.click(removes[0]);
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.removeConfirm"),
      }),
    );
    await waitFor(() => expect(mockApi.delete).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(removes[1]);
    const reads = memberReads();

    await act(async () => answer());
    expect(
      await screen.findByText(t("communitySettings.members.removed")),
    ).toBeInTheDocument();
    await waitFor(() => expect(memberReads()).toBeGreaterThan(reads));
    expect(
      screen.getByText(t("communitySettings.members.removeDialogBody")),
    ).toBeInTheDocument();
  });

  it("shows the community as not found once a user has removed themselves (#5628)", async () => {
    let isMember = true;
    mockApi.get.mockImplementation((path: string) => {
      if (path === "/api/users/me") {
        return Promise.resolve({ id: "u1", username: "alice" });
      }
      if (!isMember) {
        return Promise.reject(new ApiError(404, { reason: "not_found" }));
      }
      if (path === `/api/communities/${CID}/members`) {
        return Promise.resolve([member()]);
      }
      return Promise.resolve(
        path === `/api/communities/${CID}/roles` ? [] : community(),
      );
    });
    mockApi.delete.mockImplementation(() => {
      isMember = false;
      return Promise.resolve(undefined);
    });
    const { queryClient } = renderPage();
    // The switcher's list.
    queryClient.setQueryData(["communities"], [community()]);
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.remove"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.removeConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("community.notFound.title")),
    ).toBeInTheDocument();
    expect(queryClient.getQueryState(["communities"])?.isInvalidated).toBe(
      true,
    );
  });

  it("says that a member someone else removed is gone, and drops the row (#5670)", async () => {
    routeGet({ members: [member({ username: "alice" })], roles: [] });
    mockApi.delete.mockRejectedValue(
      new ApiError(404, { reason: "not_found" }),
    );
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.remove"),
      }),
    );
    routeGet({ members: [], roles: [] });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.removeConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.members.gone")),
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("alice")).toBeNull());
  });

  it("reads members and roles again when a role change finds either gone (#5670)", async () => {
    routeGet({
      members: [member({ roles: [] })],
      roles: [role({ id: "r1", name: "Moderator" })],
    });
    mockApi.put.mockRejectedValue(new ApiError(404, { reason: "not_found" }));
    renderPage();
    await screen.findByText("alice");
    fireEvent.click(assignButton());
    fireEvent.click(
      await screen.findByRole("menuitemcheckbox", { name: "Moderator" }),
    );
    routeGet({ members: [member({ roles: [] })], roles: [] });
    fireEvent.click(
      screen.getByRole("menuitem", {
        name: t("communitySettings.members.applyRoles"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.members.roleChangeGone")),
    ).toBeInTheDocument();
    fireEvent.click(assignButton());
    await waitFor(() =>
      expect(screen.queryByRole("menuitemcheckbox")).toBeNull(),
    );
  });

  it("surfaces a removal failure with the remove-specific copy", async () => {
    routeGet({ members: [member({ username: "alice" })], roles: [] });
    mockApi.delete.mockRejectedValue(new ApiError(500, {}));
    renderPage();
    await awaitMembers();

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.remove"),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("communitySettings.members.removeConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("communitySettings.members.removeError")),
    ).toBeInTheDocument();
  });

  it.each([
    {
      action: "remove",
      act: async () => {
        fireEvent.click(
          await screen.findByRole("button", {
            name: t("communitySettings.members.remove"),
          }),
        );
        fireEvent.click(
          screen.getByRole("button", {
            name: t("communitySettings.members.removeConfirm"),
          }),
        );
      },
      generic: "communitySettings.members.removeError",
    },
    {
      action: "demote",
      act: async () => {
        await screen.findByText("Owner", { selector: ".chip" });
        fireEvent.click(unassignButton("Owner"));
      },
      generic: "communitySettings.members.roleError",
    },
  ] as const)(
    "surfaces a 409 last_owner on $action with the last-owner copy",
    async ({ act, generic }) => {
      // The default member is the community's only Owner.
      routeGet({ members: [member()], roles: [] });
      const lastOwner = new ApiError(409, { reason: "last_owner" });
      mockApi.delete.mockRejectedValue(lastOwner);
      mockApi.put.mockRejectedValue(lastOwner);
      renderPage();
      await awaitMembers();

      await act();

      expect(
        await screen.findByText(t("communitySettings.members.errLastOwner")),
      ).toBeInTheDocument();
      expect(screen.queryByText(t(generic))).not.toBeInTheDocument();
    },
  );

  it("hides add/remove/role controls without the matching permissions", async () => {
    // No member:add, member:remove, or role:manage.
    mockCan = (code: string) =>
      code !== "member:add" &&
      code !== "member:remove" &&
      code !== "role:manage";
    routeGet({
      members: [member({ roles: [{ id: "r1", name: "Moderator" }] })],
      roles: [role()],
    });
    renderPage();
    await awaitMembers();

    await screen.findByText("alice");
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.members.add"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.members.remove"),
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: t("communitySettings.members.assignRole"),
      }),
    ).not.toBeInTheDocument();
  });

  it("shows the denied notice when member:read is absent", async () => {
    mockCan = (code: string) => code !== "member:read";
    routeGet({ members: [] });
    renderPage();
    await awaitMembers();

    expect(
      await screen.findByText(t("permissions.denied")),
    ).toBeInTheDocument();
  });

  it("routes a 403 on a role change through onForbidden (named-permission toast)", async () => {
    routeGet({
      members: [member({ roles: [] })],
      roles: [role({ id: "r1", name: "Moderator" })],
    });
    mockApi.put.mockRejectedValue(
      new ApiError(403, { reason: "forbidden", permission: "role:manage" }),
    );
    renderPage();
    await awaitMembers();

    await screen.findByText("alice");
    await pickRoles("Moderator");

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "role:manage" }),
      ),
    ).toBeInTheDocument();
  });
});
