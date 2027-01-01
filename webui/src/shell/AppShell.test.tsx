import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useEffect } from "react";
import { useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { initLanguage, t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import { useActiveCommunity } from "../permissions/ActiveCommunityProvider.tsx";
import { usePermissions } from "../permissions/useCan.ts";
import { LANDING_PATH } from "../routes.ts";
import { renderApp } from "../test/render.tsx";

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

function tokenResponse(): Response {
  return jsonResponse({
    access_token: "fresh",
    token_type: "bearer",
  });
}

const fetchMock = vi.fn();

// Sign in via the bootstrap session probe and serve the given community list to
// the shared `GET /api/communities` query the switcher reads. Each community's
// permission set holds `permissions`, empty by default.
function signedInWith(
  communities: Array<{ id: string; name: string }>,
  permissions: string[] = [],
) {
  fetchMock.mockImplementation((input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url === "/api/communities") {
      return Promise.resolve(jsonResponse(communities));
    }
    if (url.endsWith("/me/permissions")) {
      return Promise.resolve(jsonResponse({ permissions, grants: [] }));
    }
    if (url.endsWith("/servers")) {
      return Promise.resolve(jsonResponse([]));
    }
    return Promise.resolve(tokenResponse());
  });
}

function renderAt(path: string) {
  renderApp({ path });
}

// Surfaces the live URL so brand navigation can be asserted without depending
// on a guarded page's content.
function LocationProbe() {
  const { pathname } = useLocation();
  return <span data-testid="url">{pathname}</span>;
}

// Reports the path and the active community of each commit that changes either.
function CommitProbe({ onCommit }: { onCommit: (commit: string) => void }) {
  const { pathname } = useLocation();
  const { communityId } = useActiveCommunity();
  // biome-ignore lint/correctness/useExhaustiveDependencies: `onCommit` is a new function on each render
  useEffect(() => {
    onCommit(`${pathname} ${communityId}`);
  }, [pathname, communityId]);
  return null;
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  clearAccessToken();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const ALPHA = { id: "alpha", name: "Alpha" };
const BETA = { id: "beta", name: "Beta" };

function dashboardLink(): HTMLAnchorElement {
  return screen.getByRole("link", {
    name: t("nav.dashboard"),
  }) as HTMLAnchorElement;
}

describe("AppShell community switcher", () => {
  it("defaults to the first community and targets its dashboard", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/");

    const switcher = await screen.findByRole("combobox", {
      name: t("shell.switchCommunity"),
    });
    expect((switcher as HTMLSelectElement).value).toBe("alpha");
    expect(dashboardLink()).toHaveAttribute("href", "/communities/alpha");
  });

  it("switching updates the active community and re-targets the nav", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/");

    const switcher = (await screen.findByRole("combobox", {
      name: t("shell.switchCommunity"),
    })) as HTMLSelectElement;

    fireEvent.change(switcher, { target: { value: "beta" } });

    await waitFor(() =>
      expect(dashboardLink()).toHaveAttribute("href", "/communities/beta"),
    );
    expect(switcher.value).toBe("beta");
  });

  it("a deep link selects the community it points at", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/communities/beta");

    const switcher = await screen.findByRole("combobox", {
      name: t("shell.switchCommunity"),
    });
    await waitFor(() =>
      expect((switcher as HTMLSelectElement).value).toBe("beta"),
    );
    expect(dashboardLink()).toHaveAttribute("href", "/communities/beta");
  });

  it("changes the active community in the same commit as the URL (#5493)", async () => {
    signedInWith([ALPHA, BETA]);
    const commits: string[] = [];
    renderApp({
      path: "/account",
      extras: <CommitProbe onCommit={(commit) => commits.push(commit)} />,
    });
    const switcher = await screen.findByRole("combobox", {
      name: t("shell.switchCommunity"),
    });

    fireEvent.change(switcher, { target: { value: "beta" } });
    await waitFor(() => expect(switcher).toHaveValue("beta"));

    expect(commits).toEqual([
      "/account null",
      "/account alpha",
      "/communities/beta beta",
    ]);
  });

  it("a deep link requests no other community's permissions (#5493)", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/communities/beta");

    const permissionReads = () =>
      fetchMock.mock.calls
        .map(([input]) => String(input))
        .filter((url) => url.endsWith("/me/permissions"));
    await waitFor(() => expect(permissionReads()).not.toHaveLength(0));
    expect(permissionReads()).toEqual(["/api/communities/beta/me/permissions"]);
  });

  // The second path's rest decodes to a line break.
  it.each(["/communities/%62eta", "/communities/beta/servers/%0A"])(
    "a deep link selects the community of %s, as the routes do (#5512)",
    async (path) => {
      signedInWith([ALPHA, BETA]);

      renderAt(path);

      const switcher = await screen.findByRole("combobox", {
        name: t("shell.switchCommunity"),
      });
      expect(switcher).toHaveValue("beta");
    },
  );

  it("a deep link to a non-member community renders not-found, not another community (#784)", async () => {
    signedInWith([ALPHA, BETA]);

    // `gamma` is not in the caller's membership (stale bookmark / left
    // community). The dashboard must show the not-found state and the shell must
    // not adopt the stale cid — the switcher stays on the default first
    // community rather than silently listing it under the wrong URL.
    renderAt("/communities/gamma");

    expect(
      await screen.findByText(t("community.notFound.title")),
    ).toBeInTheDocument();
    const switcher = await screen.findByRole("combobox", {
      name: t("shell.switchCommunity"),
    });
    expect((switcher as HTMLSelectElement).value).toBe("alpha");
  });

  it("renders chrome in Japanese when the language override is ja", async () => {
    localStorage.setItem("mcsd.lang", "ja");
    initLanguage();
    signedInWith([ALPHA, BETA]);

    renderAt("/");

    expect(
      await screen.findByRole("combobox", { name: ja["shell.language"] }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: ja["shell.account"] }),
    ).toBeInTheDocument();

    localStorage.clear();
    initLanguage();
  });

  it("switching the language persists the choice without reloading", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/");

    const langSwitcher = (await screen.findByRole("combobox", {
      name: t("shell.language"),
    })) as HTMLSelectElement;

    const reload = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({
      ...window.location,
      reload,
    } as Location);

    fireEvent.change(langSwitcher, { target: { value: "ja" } });

    // The choice is persisted and applied in place — no full reload, which
    // would tear down an in-flight refresh rotation and could sign the user
    // out.
    expect(localStorage.getItem("mcsd.lang")).toBe("ja");
    expect(reload).not.toHaveBeenCalled();

    localStorage.clear();
    initLanguage();
  });

  it("shows the no-communities state when the caller has none", async () => {
    signedInWith([]);

    renderAt("/");

    // Once the (empty) list resolves the switcher shows the empty label; the
    // sidebar then offers the no-communities hint instead of nav links.
    const noCommunityLabel = await screen.findByText(t("shell.noCommunity"));
    expect(noCommunityLabel).toBeInTheDocument();
    // The label must not carry the generic `empty` class: it collides with the
    // empty-state CTA rule (shell.css `.empty { padding: 48px 20px }`), which
    // would override the switcher's padding and overflow the top bar.
    expect(noCommunityLabel).not.toHaveClass("empty");
    // The sidebar hint must carry the `nav-hint` class: the narrow-width
    // breakpoint rule hides `.nav-hint` so this long prose string does not
    // become the widest rail child and overflow the page when a no-community
    // user is on a phone.
    const hint = screen.getByText(t("shell.noCommunities"));
    expect(hint).toBeInTheDocument();
    expect(hint).toHaveClass("nav-hint");
    expect(
      screen.queryByRole("link", { name: t("nav.dashboard") }),
    ).not.toBeInTheDocument();
  });

  it("shows no no-communities hint while the list is loading", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/communities") {
        return new Promise<Response>(() => {});
      }
      return Promise.resolve(tokenResponse());
    });

    renderAt("/");

    expect(await screen.findByText(t("nav.community"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("shell.noCommunities")),
    ).not.toBeInTheDocument();
  });

  it("wraps the account link label so it can collapse at narrow widths", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/");

    // The account link keeps its always-visible avatar but carries its text in
    // a dedicated `.label` span, which the narrow-width topbar rule hides so
    // the trailing items do not overflow off-screen. The link's `aria-label`
    // keeps it named.
    const account = await screen.findByRole("link", {
      name: t("shell.account"),
    });
    const label = account.querySelector(".label");
    expect(label).not.toBeNull();
    expect(label).toHaveTextContent(t("shell.account"));
  });

  it("wraps each nav label so the sidebar can collapse to an icon rail", async () => {
    signedInWith([ALPHA, BETA]);

    renderAt("/");

    // At narrow widths the sidebar collapses to an icon-only rail: the nav text
    // sits in a dedicated `.label` span the breakpoint rule hides, while the
    // icon stays. The link keeps an `aria-label`, so its accessible name still
    // resolves once the visible text is hidden.
    const dashboard = await screen.findByRole("link", {
      name: t("nav.dashboard"),
    });
    const label = dashboard.querySelector(".label");
    expect(label).not.toBeNull();
    expect(label).toHaveTextContent(t("nav.dashboard"));
    expect(dashboard).toHaveAttribute("aria-label", t("nav.dashboard"));
  });

  it("shows an error with retry in the switcher when GET /communities fails", async () => {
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

    renderAt("/communities/alpha");

    // The switcher renders the error message and a retry button instead of the
    // permanent loading placeholder (the content area also shows the error, so
    // multiple elements may match).
    const errors = await screen.findAllByText(t("shell.communitiesError"));
    expect(errors.length).toBeGreaterThanOrEqual(1);
    const switcherError = errors.find(
      (el) => el.closest(".community-switcher") !== null,
    );
    expect(switcherError).toBeDefined();
    const retries = screen.getAllByRole("button", {
      name: t("shell.communitiesRetry"),
    });
    expect(retries.length).toBeGreaterThanOrEqual(1);
    expect(
      screen.queryByText(t("shell.noCommunities")),
    ).not.toBeInTheDocument();
  });

  it("keeps the working switcher when a background refetch fails", async () => {
    let failCommunities = false;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/communities") {
        if (failCommunities) {
          return Promise.resolve(new Response("", { status: 500 }));
        }
        return Promise.resolve(jsonResponse([ALPHA, BETA]));
      }
      if (url.endsWith("/me/permissions")) {
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
      }
      if (url.endsWith("/servers")) {
        return Promise.resolve(jsonResponse([]));
      }
      return Promise.resolve(tokenResponse());
    });

    const { queryClient } = renderApp({ path: "/communities/alpha" });

    const switcher = await screen.findByRole("combobox", {
      name: t("shell.switchCommunity"),
    });
    expect((switcher as HTMLSelectElement).value).toBe("alpha");

    // A background refetch fails (e.g. a network blip on window focus).
    failCommunities = true;
    queryClient.invalidateQueries({ queryKey: ["communities"] });

    await waitFor(() =>
      expect(queryClient.getQueryState(["communities"])?.status).toBe("error"),
    );

    expect(
      screen.getByRole("combobox", { name: t("shell.switchCommunity") }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("shell.communitiesError")),
    ).not.toBeInTheDocument();
  });

  it("clicking the brand navigates to the landing page", async () => {
    signedInWith([ALPHA, BETA]);

    renderApp({ path: "/account", extras: <LocationProbe /> });

    const brand = await screen.findByRole("link", { name: t("app.title") });
    expect(brand).toHaveAttribute("href", LANDING_PATH);

    fireEvent.click(brand);

    // LANDING_PATH resolves the active community and redirects to its dashboard,
    // so a click from /account lands on the active community's dashboard.
    await waitFor(() =>
      expect(screen.getByTestId("url")).toHaveTextContent("/communities/alpha"),
    );
  });
});

// Renders a marker once the active community's permission set holds
// `server:read`, so a test can tell a loaded set from one still loading.
function ReadProbe() {
  const permissions = usePermissions();
  return permissions.status === "loaded" && permissions.can("server:read") ? (
    <span data-testid="can-read" />
  ) : null;
}

// The sidebar's Create server link, if any. The empty dashboard's button has
// the same name, so the query stays inside the sidebar.
function createServerNavLink(): HTMLElement | null {
  return within(document.querySelector(".sidebar") as HTMLElement).queryByRole(
    "link",
    { name: t("nav.createServer") },
  );
}

describe("AppShell Create server link (#5999)", () => {
  it("shows the link to a member with server:create", async () => {
    signedInWith([ALPHA], ["server:read", "server:create"]);

    renderAt("/");

    await waitFor(() =>
      expect(createServerNavLink()).toHaveAttribute(
        "href",
        "/communities/alpha/servers/new",
      ),
    );
  });

  it("hides the link from a member without server:create", async () => {
    signedInWith([ALPHA], ["server:read"]);

    renderApp({ path: "/", extras: <ReadProbe /> });

    await screen.findByTestId("can-read");
    expect(dashboardLink()).toBeInTheDocument();
    expect(createServerNavLink()).not.toBeInTheDocument();
  });

  it("offers create, with no no-create hint, once a retry of a failed read succeeds", async () => {
    signedInWith([ALPHA], ["server:read", "server:create"]);
    const answer = fetchMock.getMockImplementation();
    let permissionsDown = true;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      if (permissionsDown && String(input).endsWith("/me/permissions")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({ type: "about:blank", title: "Down", status: 503 }),
            { status: 503, headers: { "content-type": "application/json" } },
          ),
        );
      }
      return answer?.(input);
    });

    renderAt("/");

    // The dashboard of Alpha, which has no servers.
    expect(
      await screen.findByText(t("permissions.loadError")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("dashboard.emptyHintNoCreate")),
    ).not.toBeInTheDocument();
    expect(createServerNavLink()).not.toBeInTheDocument();

    permissionsDown = false;
    fireEvent.click(
      screen.getByRole("button", { name: t("shell.communitiesRetry") }),
    );

    await waitFor(() => expect(createServerNavLink()).toBeInTheDocument());
    const main = document.querySelector("main") as HTMLElement;
    expect(
      within(main).getByRole("link", { name: t("dashboard.createServer") }),
    ).toHaveAttribute("href", "/communities/alpha/servers/new");
    expect(screen.getByText(t("dashboard.emptyHint"))).toBeInTheDocument();
  });
});

describe("AppShell storage banner (#4151)", () => {
  const ADMIN = {
    id: "u1",
    username: "admin",
    email: "admin@example.com",
    is_platform_admin: true,
  };
  const MEMBER = { ...ADMIN, is_platform_admin: false };
  const CAPACITY_URL = "/api/storage/capacity";

  // The community fixtures plus the current user and a capacity reading at the
  // given level. The API sets the level; the banner only reads it.
  function signedInAs(user: typeof ADMIN, level: string) {
    signedInWith([ALPHA, BETA]);
    const answer = fetchMock.getMockImplementation();
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/users/me") return Promise.resolve(jsonResponse(user));
      if (url === CAPACITY_URL)
        return Promise.resolve(
          jsonResponse({
            level,
            probe: "seaweedfs",
            total_bytes: 1_000_000,
            free_bytes: { ok: 500_000, low: 90_000 }[level] ?? 140_000,
            measured_at: "2026-01-01T00:00:00Z",
            warn_below_percent: 15,
            refuse_below_percent: 10,
          }),
        );
      return answer?.(input);
    });
  }

  it.each([
    { who: "an admin", user: ADMIN, level: "warn", shown: true },
    { who: "an admin", user: ADMIN, level: "low", shown: true },
    { who: "an admin", user: ADMIN, level: "ok", shown: false },
    { who: "an admin", user: ADMIN, level: "unknown", shown: false },
    { who: "a non-admin", user: MEMBER, level: "warn", shown: false },
  ])("$who at $level: banner shown $shown", async ({ user, level, shown }) => {
    signedInAs(user, level);

    const { queryClient } = renderApp({ path: "/communities/alpha" });

    await waitFor(() =>
      expect(queryClient.getQueryData(["users", "me"])).toBeDefined(),
    );
    // An admin's request goes out once the flag is known. Wait for its answer,
    // so a missing banner is the answer and not a race.
    await waitFor(() =>
      expect(
        queryClient.getQueryData(["storage", "capacity"]) !== undefined,
      ).toBe(user.is_platform_admin),
    );
    const requested = fetchMock.mock.calls.some(
      ([input]) => String(input) === CAPACITY_URL,
    );
    expect(requested).toBe(user.is_platform_admin);
    // Each level names its own threshold: the warning's, or the one below
    // which scheduled backups are skipped.
    const message =
      level === "low"
        ? t("shell.storageLow", { percent: 10 })
        : t("shell.storageWarn", { percent: 15 });
    expect(document.querySelector(".storage-banner")?.textContent).toBe(
      shown ? `${message} ${t("shell.storageBannerLink")}` : undefined,
    );
    expect(
      screen
        .queryByRole("link", { name: t("shell.storageBannerLink") })
        ?.getAttribute("href"),
    ).toBe(shown ? "/admin" : undefined);
  });
});
