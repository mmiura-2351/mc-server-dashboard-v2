// @vitest-environment jsdom
// Pinned to jsdom: the WAI-ARIA tabpanel focus test relies on jsdom's focus
// handling (happy-dom may not replicate tabIndex-based focusability faithfully).

/**
 * Page-specific tab tests for the community-settings page: deep links land on
 * the named tab, and a permission-denied panel remains keyboard reachable.
 * Generic URL and WAI-ARIA tab behavior lives in urlState.test.tsx.
 */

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
import { rolesKeys } from "../api/communityQueryKeys.ts";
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

// The page reads the community; each tab reads its own collection. Anything that
// is not a known collection resolves to the bare community object.
function routeGet() {
  mockApi.get.mockImplementation((path: string) => {
    if (path.startsWith(`/api/communities/${CID}/members`)) {
      return Promise.resolve([]);
    }
    if (path.startsWith(`/api/communities/${CID}/roles`)) {
      return Promise.resolve([]);
    }
    if (path.startsWith(`/api/communities/${CID}/grants`)) {
      return Promise.resolve([]);
    }
    if (path.startsWith(`/api/communities/${CID}/groups`)) {
      return Promise.resolve([]);
    }
    if (path.startsWith(`/api/communities/${CID}/audit`)) {
      return Promise.resolve({ records: [] });
    }
    return Promise.resolve({ id: CID, name: "Sakura" });
  });
}

function renderPage(
  path = `/communities/${CID}/settings`,
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
) {
  const result = render(
    <MemoryRouter initialEntries={[path]}>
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

function activeTab(): string | null {
  return (
    screen
      .getAllByRole("tab")
      .find((el) => el.getAttribute("aria-selected") === "true")?.textContent ??
    null
  );
}

describe("CommunitySettingsPage of a community that is gone (#5547)", () => {
  it("replaces the cached page once the community's read answers 404", async () => {
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    mockCan = () => true;
    routeGet();
    const { queryClient } = renderPage();
    await screen.findByRole("tablist");

    mockApi.get.mockRejectedValue(new ApiError(404, {}));
    await act(() =>
      queryClient.invalidateQueries({ queryKey: ["communities", CID] }),
    );
    expect(
      await screen.findByText(t("community.notFound.title")),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tablist")).toBeNull();
  });

  it("stays gone, on a later visit too, while its reads fail in another way (#5590)", async () => {
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    mockCan = () => true;
    routeGet();
    const { queryClient, unmount } = renderPage();
    await screen.findByRole("tablist");
    const readAgain = () =>
      act(async () => {
        await queryClient.invalidateQueries({
          queryKey: ["communities", CID],
        });
        await new Promise((resolve) => setTimeout(resolve, 5));
      });

    mockApi.get.mockRejectedValue(new ApiError(404, {}));
    await readAgain();
    mockApi.get.mockRejectedValue(new ApiError(500, {}));
    await readAgain();
    expect(screen.getByText(t("community.notFound.title"))).toBeInTheDocument();
    expect(screen.queryByRole("tablist")).toBeNull();

    unmount();
    renderPage(undefined, queryClient);
    expect(
      await screen.findByText(t("communitySettings.loadError")),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tablist")).toBeNull();
  });
});

describe("CommunitySettingsPage without community:read (#5668)", () => {
  beforeEach(() => {
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    routeGet();
    const listed = mockApi.get.getMockImplementation();
    mockApi.get.mockImplementation((path: string) =>
      path === `/api/communities/${CID}`
        ? Promise.reject(
            new ApiError(403, {
              reason: "forbidden",
              permission: "community:read",
            }),
          )
        : listed?.(path),
    );
  });

  it("opens the tabs the member may use, under the name in their list", async () => {
    mockCan = (code) => code === "member:read" || code === "member:add";
    renderPage();
    expect(
      await screen.findByRole("heading", { name: "Sakura" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("button", {
        name: t("communitySettings.members.add"),
      }),
    ).toBeInTheDocument();
  });

  it("keeps an open dialog while the refused read is sent again", async () => {
    mockCan = (code) => code === "member:read" || code === "member:add";
    const { queryClient } = renderPage();
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("communitySettings.members.add"),
      }),
    );
    fireEvent.change(
      screen.getByLabelText(t("communitySettings.members.usernameLabel")),
      { target: { value: "carol" } },
    );
    const refused = mockApi.get.getMockImplementation();
    const readAgain = () =>
      act(async () => {
        void queryClient.invalidateQueries({
          queryKey: ["communities", CID],
          exact: true,
        });
        await new Promise((resolve) => setTimeout(resolve, 5));
      });
    const dialogKept = () =>
      expect(
        screen.getByLabelText(t("communitySettings.members.usernameLabel")),
      ).toHaveValue("carol");

    mockApi.get.mockReturnValueOnce(new Promise(() => {}));
    await readAgain();
    dialogKept();
    // Then it fails in another way, as over a cached copy.
    mockApi.get.mockImplementation((path: string) =>
      path === `/api/communities/${CID}`
        ? Promise.reject(new ApiError(500, {}))
        : refused?.(path),
    );
    await readAgain();
    dialogKept();
  });

  it("tells a member with no permission so, and not to refresh", async () => {
    mockCan = () => false;
    renderPage();
    expect(
      await screen.findByText(t("permissions.denied")),
    ).toBeInTheDocument();
    expect(screen.queryByText(t("communitySettings.loadError"))).toBeNull();
  });
});

describe("CommunitySettingsPage when a tab's read is refused (#5671)", () => {
  it.each(["members", "roles", "grants", "groups"] as const)(
    "names the permission and reads the caller's set again on the %s tab",
    async (tab) => {
      setAccessToken("tok-1");
      mockApi.get.mockReset();
      mockCan = () => true;
      routeGet();
      const listed = mockApi.get.getMockImplementation();
      mockApi.get.mockImplementation((path: string) =>
        path === `/api/communities/${CID}/${tab}`
          ? Promise.reject(
              new ApiError(403, {
                reason: "forbidden",
                permission: `${tab.slice(0, -1)}:read`,
              }),
            )
          : listed?.(path),
      );
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      queryClient.setQueryData(capabilitiesKey(CID), {});
      renderPage(`/communities/${CID}/settings#${tab}`, queryClient);

      expect(await screen.findByRole("alert")).toHaveTextContent(
        t("permissions.deniedNamed", {
          permission: `${tab.slice(0, -1)}:read`,
        }),
      );
      expect(
        queryClient.getQueryState(capabilitiesKey(CID))?.isInvalidated,
      ).toBe(true);
    },
  );
});

describe("CommunitySettingsPage when a refused read is allowed again (#5671)", () => {
  it("says nothing of the old refusal, which the cached list still carries", async () => {
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    mockCan = () => true;
    routeGet();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const queryKey = rolesKeys.list(CID);
    queryClient.setQueryData(queryKey, []);
    await queryClient
      .fetchQuery({
        queryKey,
        queryFn: () =>
          Promise.reject(
            new ApiError(403, { reason: "forbidden", permission: "role:read" }),
          ),
      })
      .catch(() => {});
    renderPage(`/communities/${CID}/settings#roles`, queryClient);

    await waitFor(() =>
      expect(queryClient.getQueryState(queryKey)?.status).toBe("success"),
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("CommunitySettingsPage page-specific tabs (#514, #2058)", () => {
  beforeEach(() => {
    setAccessToken("tok-1");
    mockApi.get.mockReset();
    setCommunityId.mockReset();
    mockCan = () => true;
    routeGet();
  });
  afterEach(() => vi.clearAllMocks());

  it("deep-links to the tab named by the URL hash", async () => {
    renderPage(`/communities/${CID}/settings#audit`);
    await screen.findAllByText("Sakura");
    expect(activeTab()).toBe(t("communitySettings.tab.audit"));
  });

  it("a tabpanel whose content has no focusable element is focusable (#2058)", async () => {
    // A user without member:read lands on a permission-denied message, with no
    // focusable descendant. Without tabIndex={0} on the panel, activating the
    // tab strands the keyboard user. APG tabs: the panel is focusable when it
    // has no focusable element or its first element with content is not
    // focusable.
    mockCan = () => false;
    renderPage();
    await screen.findAllByText("Sakura");

    const panel = screen.getByRole("tabpanel");
    expect(
      panel.querySelectorAll(
        "a[href], button, input, select, textarea, [tabindex]",
      ),
    ).toHaveLength(0);

    panel.focus();
    expect(panel).toHaveFocus();
  });
});
