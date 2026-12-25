import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { COMMUNITY_PERMISSION_FAMILIES } from "../permissions/catalog.ts";
import { renderApp } from "../test/render.tsx";

const fetchMock = vi.fn();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const LISTS: Record<string, unknown> = {
  members: [{ membership_id: "m2", user_id: "u2", username: "bob", roles: [] }],
  roles: [{ id: "r1", name: "Builders", is_preset: false, permissions: [] }],
  grants: [
    {
      id: "g1",
      user_id: "u2",
      resource_type: "server",
      resource_id: "s1",
      permissions: ["server:read"],
    },
  ],
  groups: [
    { id: "p1", community_id: "c1", name: "Ops", kind: "op", players: [] },
  ],
  servers: [],
};

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset().mockImplementation(serve);
  state.member = true;
  state.communities = Promise.resolve();
  clearAccessToken();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

// Serves the community settings pages. `state.member` is whether the caller is
// still in the community c1, `state.removed` runs when an item is deleted, which
// answers 404, and `state.communities` holds back the caller's list.
const state = {
  member: true,
  removed: () => {},
  communities: Promise.resolve(),
};

async function serve(
  input: RequestInfo | URL,
  init?: RequestInit,
): Promise<Response> {
  const url = String(input);
  if (url === "/api/users/me") {
    return json({ id: "u1", username: "alice", email: "a@example.com" });
  }
  if (url === "/api/communities") {
    await state.communities;
    return json([
      ...(state.member ? [{ id: "c1", name: "Alpha" }] : []),
      { id: "c2", name: "Bravo" },
    ]);
  }
  if (url.startsWith("/api/communities/c1")) {
    if (init?.method === "DELETE") state.removed();
    if (!state.member || init?.method === "DELETE") {
      return json({ reason: "not_found" }, 404);
    }
    const list = url.split("/")[4];
    if (url.endsWith("/me/permissions")) {
      const permissions = COMMUNITY_PERMISSION_FAMILIES.flatMap(
        ({ codes }) => codes,
      );
      return json({ permissions, grants: [] });
    }
    return json(LISTS[list] ?? { id: "c1", name: "Alpha" });
  }
  if (url.endsWith("/me/permissions")) {
    return json({ permissions: [], grants: [] });
  }
  return json({ access_token: "fresh", token_type: "bearer" });
}

// The API answers 404 for all of a community once the caller is out of it, so
// the item that the action names may still be there.
it.each<[string, TranslationKey, TranslationKey, TranslationKey]>([
  [
    "members",
    "communitySettings.members.remove",
    "communitySettings.members.removeConfirm",
    "communitySettings.members.gone",
  ],
  [
    "roles",
    "communitySettings.roles.delete",
    "communitySettings.roles.deleteConfirm",
    "communitySettings.roles.gone",
  ],
  [
    "grants",
    "communitySettings.grants.revoke",
    "communitySettings.grants.revokeConfirm",
    "communitySettings.grants.gone",
  ],
  [
    "groups",
    "communitySettings.groups.delete",
    "communitySettings.groups.deleteConfirm",
    "communitySettings.groups.gone",
  ],
])(
  "says that the community is not found, not the item gone, to a caller removed from it, on the %s tab (#5703)",
  async (tab, open, confirm, gone) => {
    state.removed = () => {
      state.member = false;
    };
    renderApp({ path: `/communities/c1/settings#${tab}` });
    fireEvent.click(await screen.findByRole("button", { name: t(open) }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: t(confirm),
      }),
    );

    expect(
      await screen.findByText(t("community.notFound.title")),
    ).toBeInTheDocument();
    expect(screen.queryByText(t(gone))).toBeNull();
  },
);

it("says nothing about the item once the caller has signed out (#5703)", async () => {
  let answer = () => {};
  state.removed = () => {
    state.communities = new Promise((resolve) => {
      answer = resolve;
    });
  };
  renderApp({ path: "/communities/c1/settings#roles" });
  fireEvent.click(
    await screen.findByRole("button", {
      name: t("communitySettings.roles.delete"),
    }),
  );
  const reads = () =>
    fetchMock.mock.calls.filter(([url]) => String(url) === "/api/communities")
      .length;
  const before = reads();
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: t("communitySettings.roles.deleteConfirm"),
    }),
  );
  await waitFor(() => expect(reads()).toBeGreaterThan(before));

  fireEvent.click(screen.getByRole("link", { name: t("shell.account") }));
  fireEvent.click(
    await screen.findByRole("button", { name: t("account.signOut") }),
  );
  await screen.findByRole("button", { name: t("login.submit") });
  await act(async () => {
    answer();
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  expect(screen.queryByText(t("communitySettings.roles.gone"))).toBeNull();
});
