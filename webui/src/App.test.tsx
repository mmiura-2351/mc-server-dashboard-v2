import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { useRef } from "react";
import { type InitialEntry, useLocation, useNavigate } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { logout, refreshForRetry } from "./auth/session.ts";
import { clearAccessToken, getAuthEpoch } from "./auth/tokenStore.ts";
import { setLanguage, t } from "./i18n/index.ts";
import { ja } from "./i18n/ja.ts";
import { useActiveCommunity } from "./permissions/ActiveCommunityProvider.tsx";
import { renderApp } from "./test/render.tsx";

// Suspend the account route indefinitely so the lazy-chunk loading frame is
// observable: the component throws a never-resolving promise on render, as
// React.lazy does while its chunk is in flight. Lets the test assert which
// boundary catches the suspension — the shell's inner one, not an outer one.
// (Only that test visits the account route, so the module mock does not disturb
// the others.)
vi.mock("./pages/AccountPage.tsx", () => {
  const pending = new Promise<void>(() => {});
  return {
    AccountPage: () => {
      throw pending;
    },
  };
});

// The bootstrap session probe decides signed-in vs signed-out. A 200 token
// response signs in; a 401 signs out; a pending promise keeps it
// "bootstrapping".
function tokenResponse(): Response {
  return new Response(
    JSON.stringify({
      access_token: "fresh",
      token_type: "bearer",
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

// Route the bootstrap session probe and the community list (and its
// per-community permission fetch) so the shell can resolve an active community.
// The shell's switcher reads `GET /api/communities` via the shared
// ActiveCommunityProvider.
function signedInWith(communities: Array<{ id: string; name: string }>) {
  fetchMock.mockImplementation((input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url === "/api/communities") {
      return Promise.resolve(jsonResponse(communities));
    }
    if (url.endsWith("/me/permissions")) {
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    }
    if (url.endsWith("/servers")) {
      return Promise.resolve(jsonResponse([]));
    }
    return Promise.resolve(tokenResponse());
  });
}

// Surfaces the live URL so the deep-link redirect can be asserted without
// depending on a guarded page's content.
function LocationProbe() {
  const { pathname, search, hash } = useLocation();
  return <span data-testid="url">{`${pathname}${search}${hash}`}</span>;
}

// The browser's Back button.
function BackButton() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      test back
    </button>
  );
}

// Reports the current history entry and a way back from it.
function HistoryProbe({
  onRender,
}: {
  onRender: (entry: InitialEntry, go: (delta: number) => void) => void;
}) {
  const entry = useLocation();
  const navigate = useNavigate();
  onRender(entry, (delta) => navigate(delta));
  return null;
}

// A probe that records every (communityId, communities) pair it observes
// across renders. If the provider exposes a frame where communities are loaded
// but communityId is still null, this probe captures it.
function CommunityProbe() {
  const { communityId, communities } = useActiveCommunity();
  const log = useRef<Array<{ id: string | null; len: number | undefined }>>([]);
  log.current.push({ id: communityId, len: communities?.length });
  return <span data-testid="community-log">{JSON.stringify(log.current)}</span>;
}

function renderAt(path: string) {
  renderApp({ path, extras: <LocationProbe /> });
}

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  clearAccessToken();
  sessionStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Landing communities error state", () => {
  it("shows an error with a retry button when GET /communities fails", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/communities") {
        return Promise.resolve(
          new Response("", {
            status: 500,
            statusText: "Internal Server Error",
          }),
        );
      }
      return Promise.resolve(tokenResponse());
    });

    renderAt("/");

    // Both the Landing content area and the CommunitySwitcher show the error,
    // so multiple elements match.
    const errors = await screen.findAllByText(t("shell.communitiesError"));
    expect(errors.length).toBeGreaterThanOrEqual(1);
    const retries = screen.getAllByRole("button", {
      name: t("shell.communitiesRetry"),
    });
    expect(retries.length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(t("auth.loading"))).not.toBeInTheDocument();
  });

  it("retry button re-fetches communities after an error", async () => {
    let callCount = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/communities") {
        callCount++;
        if (callCount <= 1) {
          return Promise.resolve(new Response("", { status: 500 }));
        }
        return Promise.resolve(jsonResponse([{ id: "alpha", name: "Alpha" }]));
      }
      if (url.endsWith("/me/permissions")) {
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
      }
      if (url.endsWith("/servers")) {
        return Promise.resolve(jsonResponse([]));
      }
      return Promise.resolve(tokenResponse());
    });

    renderApp({ path: "/", extras: <LocationProbe /> });

    // Both the switcher and the Landing content area have a retry button.
    const retryButtons = await screen.findAllByRole("button", {
      name: t("shell.communitiesRetry"),
    });

    // The second attempt succeeds and redirects to the dashboard.
    fireEvent.click(retryButtons[0]);

    await waitFor(() =>
      expect(screen.getByTestId("url").textContent).toBe("/communities/alpha"),
    );
  });
});

describe("App route guards", () => {
  it("shows a neutral loading state while the session bootstraps", async () => {
    // Hold the bootstrap probe in flight; it is released below so that no
    // pending request outlives the test.
    let release: (r: Response) => void = () => {};
    fetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );

    renderAt("/communities/demo");

    expect(screen.getByText(t("auth.loading"))).toBeInTheDocument();
    // No redirect flash to /login while bootstrapping.
    expect(
      screen.queryByRole("button", { name: t("login.submit") }),
    ).not.toBeInTheDocument();

    release(new Response("", { status: 401 }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("login.submit") }),
      ).toBeInTheDocument(),
    );
  });

  it("redirects signed-out users from a shell route to /login", async () => {
    fetchMock.mockResolvedValue(new Response("", { status: 401 }));

    renderAt("/communities/demo");

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("login.submit") }),
      ).toBeInTheDocument(),
    );
    expect(
      screen.queryByRole("heading", { name: t("page.dashboard") }),
    ).not.toBeInTheDocument();
  });

  it("renders the shell for signed-in users", async () => {
    signedInWith([{ id: "alpha", name: "Alpha" }]);

    renderAt("/communities/alpha");

    await waitFor(() =>
      expect(
        screen.getByRole("heading", { name: t("page.dashboard") }),
      ).toBeInTheDocument(),
    );
    // The community-scoped nav resolves once the community list arrives.
    await waitFor(() =>
      expect(
        screen.getByRole("link", { name: t("nav.dashboard") }),
      ).toBeInTheDocument(),
    );
  });

  it("redirects signed-in users away from /login to the dashboard", async () => {
    signedInWith([{ id: "alpha", name: "Alpha" }]);

    renderAt("/login");

    await waitFor(() =>
      expect(
        screen.getByRole("heading", { name: t("page.dashboard") }),
      ).toBeInTheDocument(),
    );
    expect(
      screen.queryByRole("button", { name: t("login.submit") }),
    ).not.toBeInTheDocument();
  });

  it("returns to the requested deep link, query and hash included, after login (#5513)", async () => {
    // Bootstrap signed-out, but let /api/auth/login succeed and the community
    // list resolve so the shell can render the originally requested route.
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/auth/session") {
        return Promise.resolve(new Response("", { status: 401 }));
      }
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse([{ id: "demo", name: "Demo" }]));
      }
      if (url.endsWith("/me/permissions")) {
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
      }
      return Promise.resolve(tokenResponse());
    });

    renderAt("/communities/demo/servers/s1?tab=logs#files");

    // Bounced to /login with the deep link stashed in router state.
    const button = await screen.findByRole("button", {
      name: t("login.submit"),
    });
    expect(screen.getByTestId("url").textContent).toBe("/login");

    fireEvent.change(screen.getByLabelText(t("auth.fieldUsername")), {
      target: { value: "alice" },
    });
    fireEvent.change(screen.getByLabelText(t("auth.fieldPassword")), {
      target: { value: "a-password" },
    });
    fireEvent.click(button);

    await waitFor(() =>
      expect(screen.getByTestId("url").textContent).toBe(
        "/communities/demo/servers/s1?tab=logs#files",
      ),
    );
  });

  it("says the session expired and returns to the full URL after login (#5495)", async () => {
    signedInWith([{ id: "alpha", name: "Alpha" }]);
    renderAt("/communities/alpha?q=1#part");
    await screen.findByRole("heading", { name: t("page.dashboard") });

    fetchMock.mockResolvedValueOnce(new Response("", { status: 401 }));
    await act(() => refreshForRetry(getAuthEpoch()));

    expect(await screen.findByText(t("login.sessionExpired"))).toBeVisible();

    fireEvent.change(screen.getByLabelText(t("auth.fieldUsername")), {
      target: { value: "alice" },
    });
    fireEvent.change(screen.getByLabelText(t("auth.fieldPassword")), {
      target: { value: "secret" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("login.submit") }));

    await screen.findByRole("heading", { name: t("page.dashboard") });
    expect(screen.getByTestId("url").textContent).toBe(
      "/communities/alpha?q=1#part",
    );
  });

  it("lands on the default page at the sign-in after a logout (#5499)", async () => {
    signedInWith([
      { id: "alpha", name: "Alpha" },
      { id: "beta", name: "Beta" },
    ]);
    renderAt("/communities/beta?q=1");
    await screen.findByRole("heading", { name: t("page.dashboard") });

    await act(() => logout());
    fireEvent.change(await screen.findByLabelText(t("auth.fieldUsername")), {
      target: { value: "bob" },
    });
    fireEvent.change(screen.getByLabelText(t("auth.fieldPassword")), {
      target: { value: "secret" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("login.submit") }));

    await screen.findByRole("heading", { name: t("page.dashboard") });
    expect(screen.getByTestId("url").textContent).toBe("/communities/alpha");
  });

  it("lands on the default page after a logout, a reload and Back (#5522)", async () => {
    signedInWith([
      { id: "alpha", name: "Alpha" },
      { id: "beta", name: "Beta" },
    ]);
    let login: InitialEntry = "/login";
    let back = () => {};
    const extras = (
      <>
        <LocationProbe />
        <HistoryProbe
          onRender={(entry, go) => {
            login = entry;
            back = () => go(-1);
          }}
        />
      </>
    );
    const { unmount } = renderApp({ path: "/communities/beta", extras });
    await screen.findByRole("heading", { name: t("page.dashboard") });
    await act(() => logout());
    await screen.findByLabelText(t("auth.fieldUsername"));

    // A reload keeps the history and its entries' state, and nothing else.
    unmount();
    fetchMock.mockResolvedValueOnce(new Response("", { status: 401 }));
    renderApp({ history: ["/communities/beta", login], extras });
    await screen.findByLabelText(t("auth.fieldUsername"));
    await act(async () => back());

    fireEvent.change(await screen.findByLabelText(t("auth.fieldUsername")), {
      target: { value: "bob" },
    });
    fireEvent.change(screen.getByLabelText(t("auth.fieldPassword")), {
      target: { value: "secret" },
    });
    fireEvent.click(screen.getByRole("button", { name: t("login.submit") }));
    await screen.findByRole("heading", { name: t("page.dashboard") });
    expect(screen.getByTestId("url").textContent).toBe("/communities/alpha");
  });

  describe("the return target after a logout, across a reload (#5540)", () => {
    let entry: InitialEntry = "/";
    let go = (_delta: number) => {};
    const extras = (
      <>
        <LocationProbe />
        <HistoryProbe
          onRender={(current, move) => {
            entry = current;
            go = move;
          }}
        />
      </>
    );
    async function signIn() {
      fireEvent.change(await screen.findByLabelText(t("auth.fieldUsername")), {
        target: { value: "bob" },
      });
      fireEvent.change(screen.getByLabelText(t("auth.fieldPassword")), {
        target: { value: "secret" },
      });
      fireEvent.click(screen.getByRole("button", { name: t("login.submit") }));
      await screen.findByRole("heading", { name: t("page.dashboard") });
    }
    // Sign in on Beta's dashboard and out again. Returns the login entry.
    async function logOutOnBeta() {
      signedInWith([
        { id: "alpha", name: "Alpha" },
        { id: "beta", name: "Beta" },
      ]);
      const { unmount } = renderApp({ path: "/communities/beta", extras });
      await screen.findByRole("heading", { name: t("page.dashboard") });
      await act(() => logout());
      await screen.findByLabelText(t("auth.fieldUsername"));
      return { login: entry, unmount };
    }
    // A reload, signed out, in the same tab.
    function reload(options: Parameters<typeof renderApp>[0]) {
      fetchMock.mockResolvedValueOnce(new Response("", { status: 401 }));
      return renderApp({ ...options, extras });
    }

    it("is the default page after a reload of another page and Back", async () => {
      const { login, unmount } = await logOutOnBeta();
      unmount();
      reload({ history: ["/communities/beta", login, "/register"] });
      await screen.findByRole("button", { name: t("register.submit") });
      await act(async () => go(-2));
      await signIn();

      expect(screen.getByTestId("url").textContent).toBe("/communities/alpha");
    });

    it("is the page of that link after the login page is loaded again (#5589)", async () => {
      const { unmount } = await logOutOnBeta();
      unmount();
      const fresh = reload({ path: "/communities/beta", newEntry: true });
      await screen.findByLabelText(t("auth.fieldUsername"));
      const login = entry;
      fresh.unmount();
      reload({ history: [login] });
      await signIn();

      expect(screen.getByTestId("url").textContent).toBe("/communities/beta");
    });

    // Stored before the logout: by a link that needed a sign-in, or an expiry.
    it.each<[string, InitialEntry]>([
      [
        "state",
        {
          pathname: "/login",
          state: { from: { pathname: "/communities/beta" } },
        },
      ],
      ["URL", "/login?reason=expired&next=%2Fcommunities%2Fbeta"],
    ])(
      "is not the page an earlier login entry holds in its %s (#5589)",
      async (_where, earlier) => {
        const { login, unmount } = await logOutOnBeta();
        unmount();
        reload({ history: [earlier, login] });
        await screen.findByLabelText(t("auth.fieldUsername"));
        await act(async () => go(-1));
        await signIn();

        expect(screen.getByTestId("url").textContent).toBe(
          "/communities/alpha",
        );
      },
    );

    it("is the page again once someone has signed in since", async () => {
      const { login, unmount } = await logOutOnBeta();
      await signIn();
      unmount();
      reload({ history: [login, "/communities/beta"], index: 0 });
      await screen.findByLabelText(t("auth.fieldUsername"));
      await act(async () => go(1));
      await signIn();

      expect(screen.getByTestId("url").textContent).toBe("/communities/beta");
    });

    it("is the page of a link opened afresh in the tab", async () => {
      const { unmount } = await logOutOnBeta();
      unmount();
      reload({ path: "/communities/beta", newEntry: true });
      await signIn();

      expect(screen.getByTestId("url").textContent).toBe("/communities/beta");
    });
  });

  it("keeps the shell mounted while a lazy route chunk loads", async () => {
    signedInWith([{ id: "alpha", name: "Alpha" }]);

    renderAt("/account");

    // The account route suspends (mocked above), so the content area shows the
    // loading fallback — but the shell chrome must stay mounted. With the
    // Suspense boundary inside AppShell around <Outlet>, the sidebar nav renders
    // alongside the fallback instead of being torn down to the bare fallback.
    await waitFor(() =>
      expect(
        screen.getByRole("link", { name: t("nav.dashboard") }),
      ).toBeInTheDocument(),
    );
    expect(screen.getByText(t("auth.loading"))).toBeInTheDocument();
  });

  it("never flashes NoCommunityPage while the default community resolves", async () => {
    signedInWith([{ id: "alpha", name: "Alpha" }]);

    renderApp({
      path: "/",
      extras: (
        <>
          <LocationProbe />
          <CommunityProbe />
        </>
      ),
    });

    await waitFor(() =>
      expect(screen.getByTestId("url").textContent).toBe("/communities/alpha"),
    );

    // Verify no frame had communities loaded (len > 0) while communityId was
    // null — that would be the NoCommunityPage flash.
    const log = JSON.parse(
      screen.getByTestId("community-log").textContent ?? "[]",
    );
    const flash = log.some(
      (entry: { id: string | null; len: number | undefined }) =>
        entry.len !== undefined && entry.len > 0 && entry.id === null,
    );
    expect(flash).toBe(false);
  });

  describe("after a community delete from the General tab (#4640)", () => {
    // An owner who may delete. GET /api/communities answers `before` until the
    // DELETE; the refetch after it is held until the returned `release` is
    // called, a slow list GET.
    function ownerDeleting(
      before: Array<{ id: string; name: string }>,
      after: Array<{ id: string; name: string }>,
    ) {
      let deleted = false;
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      fetchMock.mockImplementation(
        (input: RequestInfo | URL, init?: RequestInit) => {
          const url = typeof input === "string" ? input : input.toString();
          if (init?.method === "DELETE") {
            deleted = true;
            return Promise.resolve(new Response(null, { status: 204 }));
          }
          if (url === "/api/communities") {
            return deleted
              ? held.then(() => jsonResponse(after))
              : Promise.resolve(jsonResponse(before));
          }
          if (url.endsWith("/me/permissions")) {
            return Promise.resolve(
              jsonResponse({ permissions: ["community:delete"], grants: [] }),
            );
          }
          const community = before.find(
            (c) => url === `/api/communities/${c.id}`,
          );
          if (community !== undefined) {
            return Promise.resolve(jsonResponse(community));
          }
          if (url.endsWith("/servers")) {
            return Promise.resolve(jsonResponse([]));
          }
          return Promise.resolve(tokenResponse());
        },
      );
      return () => release();
    }

    async function deleteCommunity(name: string) {
      fireEvent.click(
        await screen.findByRole("button", {
          name: t("communitySettings.general.deleteButton"),
        }),
      );
      fireEvent.change(screen.getByPlaceholderText(name), {
        target: { value: name },
      });
      fireEvent.click(
        screen.getByRole("button", {
          name: t("communitySettings.general.deleteConfirm"),
        }),
      );
    }

    it("lands on the empty state when the only community is deleted", async () => {
      const release = ownerDeleting([{ id: "beta", name: "Beta" }], []);
      renderAt("/communities/beta/settings#general");

      await deleteCommunity("Beta");

      expect(
        await screen.findByRole("heading", { name: t("noCommunity.title") }),
      ).toBeInTheDocument();
      release();
      await waitFor(() =>
        expect(screen.getByTestId("url").textContent).toBe("/"),
      );
      expect(
        screen.getByRole("heading", { name: t("noCommunity.title") }),
      ).toBeInTheDocument();
    });

    it("lands on the surviving community when one of two is deleted", async () => {
      const alpha = { id: "alpha", name: "Alpha" };
      const release = ownerDeleting(
        [alpha, { id: "beta", name: "Beta" }],
        [alpha],
      );
      renderAt("/communities/beta/settings#general");

      await deleteCommunity("Beta");

      await waitFor(() =>
        expect(screen.getByTestId("url").textContent).toBe(
          "/communities/alpha",
        ),
      );
      release();
      await waitFor(() =>
        expect(
          screen.getByRole("heading", { name: t("page.dashboard") }),
        ).toBeInTheDocument(),
      );
      expect(screen.getByTestId("url").textContent).toBe("/communities/alpha");
      expect(
        screen.queryByText(t("community.notFound.title")),
      ).not.toBeInTheDocument();
    });

    it("does not move a user who left before the delete ended (#5587)", async () => {
      const alpha = { id: "alpha", name: "Alpha" };
      const gamma = { id: "gamma", name: "Gamma" };
      const release = ownerDeleting(
        [alpha, { id: "beta", name: "Beta" }, gamma],
        [alpha, gamma],
      );
      const answer = fetchMock.getMockImplementation();
      let endDelete = () => {};
      const deleteEnds = new Promise<void>((resolve) => {
        endDelete = resolve;
      });
      fetchMock.mockImplementation(async (input, init) => {
        if (init?.method === "DELETE") await deleteEnds;
        return answer?.(input, init);
      });
      renderApp({
        history: [
          "/communities/gamma/settings#general",
          "/communities/beta/settings#general",
        ],
        extras: (
          <>
            <LocationProbe />
            <BackButton />
            <CommunityProbe />
          </>
        ),
      });
      await deleteCommunity("Beta");
      fireEvent.click(screen.getByRole("button", { name: "test back" }));
      await screen.findByRole("heading", { name: "Gamma" });

      endDelete();
      await screen.findByText(t("communitySettings.general.deleted"));
      release();
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

      expect(screen.getByTestId("url").textContent).toBe(
        "/communities/gamma/settings#general",
      );
      expect(screen.getByRole("heading", { name: "Gamma" })).toBeVisible();
      const seen = JSON.parse(
        screen.getByTestId("community-log").textContent ?? "[]",
      );
      expect(seen.at(-1)).toEqual({ id: "gamma", len: 2 });
    });

    it("ends a delete as it would have after a language switch, in the new language (#5630)", async () => {
      const alpha = { id: "alpha", name: "Alpha" };
      const release = ownerDeleting(
        [alpha, { id: "beta", name: "Beta" }],
        [alpha],
      );
      const answer = fetchMock.getMockImplementation();
      let endDelete = () => {};
      const deleteEnds = new Promise<void>((resolve) => {
        endDelete = resolve;
      });
      fetchMock.mockImplementation(async (input, init) => {
        if (init?.method === "DELETE") await deleteEnds;
        return answer?.(input, init);
      });
      renderAt("/communities/beta/settings#general");
      await deleteCommunity("Beta");
      try {
        act(() => setLanguage("ja"));
        await screen.findByRole("tab", {
          name: ja["communitySettings.tab.general"],
        });

        endDelete();
        expect(
          await screen.findByText(ja["communitySettings.general.deleted"]),
        ).toBeInTheDocument();
        release();
        await waitFor(() =>
          expect(screen.getByTestId("url").textContent).toBe(
            "/communities/alpha",
          ),
        );
      } finally {
        act(() => setLanguage("en"));
      }
    });

    it("leaves the page when the list drops the community before its delete ends (#5587)", async () => {
      const alpha = { id: "alpha", name: "Alpha" };
      const release = ownerDeleting(
        [alpha, { id: "beta", name: "Beta" }],
        [alpha],
      );
      const answer = fetchMock.getMockImplementation();
      let endDelete = () => {};
      const deleteEnds = new Promise<void>((resolve) => {
        endDelete = resolve;
      });
      // The delete takes effect at once, and its answer is held.
      fetchMock.mockImplementation(async (input, init) => {
        const response = await answer?.(input, init);
        if (init?.method === "DELETE") await deleteEnds;
        return response;
      });
      const { queryClient } = renderApp({
        path: "/communities/beta/settings#general",
        extras: <LocationProbe />,
      });
      await deleteCommunity("Beta");
      release();
      await act(() =>
        queryClient.refetchQueries({ queryKey: ["communities"], exact: true }),
      );
      await screen.findByText(t("community.notFound.title"));

      await act(async () => endDelete());
      await waitFor(() =>
        expect(screen.getByTestId("url").textContent).toBe(
          "/communities/alpha",
        ),
      );
    });

    it("never shows the community as not found on the way out of a delete (#5514)", async () => {
      const alpha = { id: "alpha", name: "Alpha" };
      const release = ownerDeleting(
        [alpha, { id: "beta", name: "Beta" }],
        [alpha],
      );
      renderAt("/communities/beta/settings#general");
      await screen.findByRole("button", {
        name: t("communitySettings.general.deleteButton"),
      });
      // Every node the page adds, also one gone again before a query runs.
      const added: string[] = [];
      const observer = new MutationObserver((records) => {
        for (const { addedNodes } of records) {
          for (const node of addedNodes) added.push(node.textContent ?? "");
        }
      });
      observer.observe(document.body, { childList: true, subtree: true });

      await deleteCommunity("Beta");
      await screen.findByRole("heading", { name: t("page.dashboard") });
      release();
      observer.disconnect();

      const shown = added.join(" ");
      expect(shown).toContain(t("communitySettings.general.deleted"));
      expect(shown).not.toContain(t("community.notFound.title"));
    });

    it("shows a deleted community as gone on a Back as soon as the delete lands (#5547)", async () => {
      const release = ownerDeleting(
        [
          { id: "alpha", name: "Alpha" },
          { id: "beta", name: "Beta" },
        ],
        [{ id: "alpha", name: "Alpha" }],
      );
      renderApp({
        path: "/communities/beta/settings#general",
        extras: (
          <>
            <LocationProbe />
            <BackButton />
          </>
        ),
      });
      // Back in the first task after the message shows, as a popstate is one.
      const wentBack = new Promise<void>((resolve) => {
        const observer = new MutationObserver(() => {
          if (screen.queryByText(t("communitySettings.general.deleted"))) {
            observer.disconnect();
            setTimeout(() => {
              fireEvent.click(
                screen.getByRole("button", { name: "test back" }),
              );
              resolve();
            });
          }
        });
        observer.observe(document.body, { childList: true, subtree: true });
      });
      await deleteCommunity("Beta");
      await act(() => wentBack);
      release();

      expect(
        await screen.findByText(t("community.notFound.title")),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: t("communitySettings.general.deleteButton"),
        }),
      ).toBeNull();
    });

    it("shows a deleted community's settings as gone on Back (#5514)", async () => {
      const alpha = { id: "alpha", name: "Alpha" };
      const release = ownerDeleting(
        [alpha, { id: "beta", name: "Beta" }],
        [alpha],
      );
      renderApp({
        path: "/communities/beta/settings#general",
        extras: (
          <>
            <LocationProbe />
            <BackButton />
          </>
        ),
      });
      await deleteCommunity("Beta");
      await waitFor(() =>
        expect(screen.getByTestId("url").textContent).toBe(
          "/communities/alpha",
        ),
      );
      release();

      fireEvent.click(screen.getByRole("button", { name: "test back" }));
      await waitFor(() =>
        expect(screen.getByTestId("url").textContent).toBe(
          "/communities/beta/settings#general",
        ),
      );
      expect(
        await screen.findByText(t("community.notFound.title")),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", {
          name: t("communitySettings.general.deleteButton"),
        }),
      ).toBeNull();
    });
  });

  it("renders the login page for signed-out users without shell chrome", async () => {
    fetchMock.mockResolvedValue(new Response("", { status: 401 }));

    renderAt("/login");

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: t("login.submit") }),
      ).toBeInTheDocument(),
    );
    expect(
      screen.queryByRole("link", { name: t("nav.dashboard") }),
    ).not.toBeInTheDocument();
  });
});
