import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import {
  ActiveCommunityProvider,
  useActiveCommunity,
} from "./ActiveCommunityProvider.tsx";
import type { PermissionCode } from "./catalog.ts";
import type { ResourceRef } from "./resolve.ts";
import { type Permissions, usePermissions } from "./useCan.ts";
import { useOnForbidden } from "./useOnForbidden.ts";

// The session core is stubbed: these tests exercise the capability layer, not
// the bootstrap. A signed-in session is the precondition for fetching.
vi.mock("../auth/SessionProvider.tsx", () => ({
  useSession: () => ({ status: "signed-in", logout: vi.fn() }),
}));

const fetchMock = vi.fn();

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

/** Match a request URL (fetch is called with a path string). */
function urlOf(call: unknown[]): string {
  return String(call[0]);
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  setAccessToken("test-token");
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function wrap(ui: ReactNode, client: QueryClient) {
  return (
    <QueryClientProvider client={client}>
      <ToastProvider>
        <MemoryRouter>
          <ActiveCommunityProvider>{ui}</ActiveCommunityProvider>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>
  );
}

// A check's answer once the set is loaded, or the set's status until then.
function answer(
  permissions: Permissions,
  code: PermissionCode,
  resource?: ResourceRef,
): string {
  return permissions.status === "loaded"
    ? String(permissions.can(code, resource))
    : permissions.status;
}

function newClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
}

function CanProbe() {
  const { communityId } = useActiveCommunity();
  const permissions = usePermissions();
  return (
    <div>
      <span data-testid="cid">{communityId ?? "none"}</span>
      <span data-testid="start">{answer(permissions, "server:start")}</span>
      <span data-testid="start-s1">
        {answer(permissions, "server:start", { serverId: "s1" })}
      </span>
    </div>
  );
}

describe("default-community selection", () => {
  it("defaults the active community to the first from GET /communities", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(
          jsonResponse([
            { id: "c1", name: "First" },
            { id: "c2", name: "Second" },
          ]),
        );
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    render(wrap(<CanProbe />, newClient()));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );
  });

  it("leaves the active community null when the user has none", async () => {
    fetchMock.mockResolvedValue(jsonResponse([]));

    render(wrap(<CanProbe />, newClient()));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("none"),
    );
    expect(
      fetchMock.mock.calls.some((c) => urlOf(c).includes("/me/permissions")),
    ).toBe(false);
  });
});

describe("can() resolution against the fetched set", () => {
  it("resolves community codes and matching resource grants for the active community", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse([{ id: "c1", name: "First" }]));
      }
      return Promise.resolve(
        jsonResponse({
          permissions: [],
          grants: [
            {
              resource_type: "server",
              resource_id: "s1",
              permissions: ["server:start"],
            },
          ],
        }),
      );
    });

    render(wrap(<CanProbe />, newClient()));

    await waitFor(() =>
      expect(screen.getByTestId("start-s1")).toHaveTextContent("true"),
    );
    // Community-wide check is denied: the grant is server-scoped.
    expect(screen.getByTestId("start")).toHaveTextContent("false");
  });
});

function IsolationSwitcher() {
  const { communityId, setCommunityId } = useActiveCommunity();
  const permissions = usePermissions();
  return (
    <div>
      <span data-testid="cid">{communityId ?? "none"}</span>
      <span data-testid="start">{answer(permissions, "server:start")}</span>
      <button type="button" onClick={() => setCommunityId("c2")}>
        to-c2
      </button>
    </div>
  );
}

describe("per-community cache isolation", () => {
  it("fetches and caches each community's set separately", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(
          jsonResponse([
            { id: "c1", name: "First" },
            { id: "c2", name: "Second" },
          ]),
        );
      }
      if (url.includes("/api/communities/c1/")) {
        return Promise.resolve(
          jsonResponse({ permissions: ["server:start"], grants: [] }),
        );
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    render(wrap(<IsolationSwitcher />, newClient()));

    await waitFor(() =>
      expect(screen.getByTestId("start")).toHaveTextContent("true"),
    );

    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("start")).toHaveTextContent("false"),
    );

    const permCalls = fetchMock.mock.calls.filter((c) =>
      urlOf(c).includes("/me/permissions"),
    );
    expect(permCalls.map(urlOf)).toEqual([
      "/api/communities/c1/me/permissions",
      "/api/communities/c2/me/permissions",
    ]);
  });
});

function ReconciliationSwitcher() {
  const { communityId, setCommunityId, communities } = useActiveCommunity();
  return (
    <div>
      <span data-testid="cid">{communityId ?? "none"}</span>
      {/* The loaded list, so a test can wait for a specific refetch to land
          before asserting what the selection did. */}
      <span data-testid="list">
        {communities === undefined
          ? "loading"
          : communities.map((c) => c.id).join(",") || "empty"}
      </span>
      <button type="button" onClick={() => setCommunityId("c2")}>
        to-c2
      </button>
    </div>
  );
}

function NullSetter() {
  const { communityId, setCommunityId } = useActiveCommunity();
  return (
    <div>
      <span data-testid="cid">{communityId ?? "none"}</span>
      <button type="button" onClick={() => setCommunityId(null)}>
        clear
      </button>
    </div>
  );
}

describe("selection reconciliation when the active community vanishes", () => {
  it("falls back to the first community when the selected one disappears from the list", async () => {
    let communitiesResponse = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse(communitiesResponse));
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    const client = newClient();
    render(wrap(<ReconciliationSwitcher />, client));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );

    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );

    // The server removes c2 from the user's community list, then a refetch runs
    // (as window-focus would trigger).
    communitiesResponse = [{ id: "c1", name: "First" }];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );
  });

  it("falls back to null when the list becomes empty after the selected community vanishes", async () => {
    let communitiesResponse: { id: string; name: string }[] = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse(communitiesResponse));
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    const client = newClient();
    render(wrap(<ReconciliationSwitcher />, client));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );

    // Explicitly select c2 so the selection is user-driven.
    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );

    communitiesResponse = [];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("none"),
    );
  });

  it("keeps the fallback when the vanished community reappears in a later list", async () => {
    let communitiesResponse = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse(communitiesResponse));
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    const client = newClient();
    render(wrap(<ReconciliationSwitcher />, client));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );

    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );

    // c2 vanishes from a loaded list: the provider falls back to c1.
    communitiesResponse = [{ id: "c1", name: "First" }];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );

    // c2 comes back (re-invited, or a transiently inconsistent list). The stale
    // selection must not resurrect: the user stays on c1 until they switch.
    communitiesResponse = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });
    await waitFor(() =>
      expect(screen.getByTestId("list")).toHaveTextContent("c1,c2"),
    );

    expect(screen.getByTestId("cid")).toHaveTextContent("c1");
  });

  it("keeps the selection when a refetch fails instead of treating it as absent", async () => {
    const communitiesResponse = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    let failCommunities = false;
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return failCommunities
          ? Promise.reject(new Error("network down"))
          : Promise.resolve(jsonResponse(communitiesResponse));
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    const client = newClient();
    render(wrap(<ReconciliationSwitcher />, client));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );
    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );

    // A failed fetch says nothing about the selection's fate.
    failCommunities = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });

    failCommunities = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });
    await waitFor(() =>
      expect(screen.getByTestId("list")).toHaveTextContent("c1,c2"),
    );

    expect(screen.getByTestId("cid")).toHaveTextContent("c2");
  });

  it("keeps the selection when the list is momentarily empty", async () => {
    let communitiesResponse: { id: string; name: string }[] = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse(communitiesResponse));
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    const client = newClient();
    render(wrap(<ReconciliationSwitcher />, client));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );
    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );

    // An empty list is not evidence that c2 specifically is gone.
    communitiesResponse = [];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });
    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("none"),
    );

    communitiesResponse = [
      { id: "c1", name: "First" },
      { id: "c2", name: "Second" },
    ];
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["communities"] });
    });
    await waitFor(() =>
      expect(screen.getByTestId("list")).toHaveTextContent("c1,c2"),
    );

    expect(screen.getByTestId("cid")).toHaveTextContent("c2");
  });

  it("keeps a selection made while the list is still loading", async () => {
    let releaseCommunities = (): void => {};
    const communitiesLoaded = new Promise<void>((resolve) => {
      releaseCommunities = resolve;
    });
    fetchMock.mockImplementation(async (url: string) => {
      if (url === "/api/communities") {
        await communitiesLoaded;
        return jsonResponse([
          { id: "c1", name: "First" },
          { id: "c2", name: "Second" },
        ]);
      }
      return jsonResponse({ permissions: [], grants: [] });
    });

    render(wrap(<ReconciliationSwitcher />, newClient()));

    // Selection made before any list has loaded: nothing can confirm it absent.
    act(() => {
      screen.getByRole("button", { name: "to-c2" }).click();
    });
    expect(screen.getByTestId("cid")).toHaveTextContent("none");

    await act(async () => {
      releaseCommunities();
      await communitiesLoaded;
    });

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c2"),
    );
  });

  it("falls back to the first community when setCommunityId(null) is called with remaining communities", async () => {
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(
          jsonResponse([
            { id: "c1", name: "First" },
            { id: "c2", name: "Second" },
          ]),
        );
      }
      return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
    });

    render(wrap(<NullSetter />, newClient()));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );

    // The self-delete flow: setCommunityId(null) with communities still
    // available. The provider should fall back to the first community.
    act(() => {
      screen.getByRole("button", { name: "clear" }).click();
    });

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );
  });
});

function ForbiddenProbe() {
  const onForbidden = useOnForbidden();
  const { communityId } = useActiveCommunity();
  const permissions = usePermissions();
  return (
    <div>
      <span data-testid="cid">{communityId ?? "none"}</span>
      <span data-testid="start">{answer(permissions, "server:start")}</span>
      <button
        type="button"
        onClick={() =>
          onForbidden(
            new ApiError(403, {
              reason: "forbidden",
              permission: "server:start",
            }),
          )
        }
      >
        forbid
      </button>
    </div>
  );
}

describe("re-fetch on 403", () => {
  it("re-fetches the active community's capabilities after a 403", async () => {
    let permCallCount = 0;
    fetchMock.mockImplementation((url: string) => {
      if (url === "/api/communities") {
        return Promise.resolve(jsonResponse([{ id: "c1", name: "First" }]));
      }
      permCallCount += 1;
      // First fetch lacks the code; after the 403 re-fetch it is granted.
      return Promise.resolve(
        jsonResponse(
          permCallCount === 1
            ? { permissions: [], grants: [] }
            : { permissions: ["server:start"], grants: [] },
        ),
      );
    });

    render(wrap(<ForbiddenProbe />, newClient()));

    await waitFor(() =>
      expect(screen.getByTestId("cid")).toHaveTextContent("c1"),
    );
    await waitFor(() =>
      expect(screen.getByTestId("start")).toHaveTextContent("false"),
    );
    expect(permCallCount).toBe(1);

    act(() => {
      screen.getByRole("button", { name: "forbid" }).click();
    });

    await waitFor(() => expect(permCallCount).toBeGreaterThanOrEqual(2));
    await waitFor(() =>
      expect(screen.getByTestId("start")).toHaveTextContent("true"),
    );
  });
});
