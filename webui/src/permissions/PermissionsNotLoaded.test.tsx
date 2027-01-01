import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { t } from "../i18n/index.ts";
import { meta } from "../test/meta.ts";
import { installMockWebSocket } from "../test/mockWebSocket.ts";
import { renderApp } from "../test/render.tsx";

// The pages whose text claims a denial, each with the read it waits for besides
// the permission set, and the denial itself.
const SERVER = "/api/communities/alpha/servers/s1";
const COMMUNITY = "/api/communities/alpha";
const PAGES: Array<[string, string, string, string]> = [
  [
    "the create wizard",
    "/communities/alpha/servers/new",
    "/api/communities",
    t("serverCreate.denied"),
  ],
  [
    "the Files tab",
    "/communities/alpha/servers/s1#files",
    SERVER,
    t("files.denied"),
  ],
  [
    "the Backups tab",
    "/communities/alpha/servers/s1#backups",
    SERVER,
    t("backups.noRead"),
  ],
  [
    "the Schedules tab",
    "/communities/alpha/servers/s1#schedules",
    SERVER,
    t("schedules.noRead"),
  ],
  [
    "the Plugins tab",
    "/communities/alpha/servers/s1#plugins",
    SERVER,
    t("plugins.noRead").replace(
      "{nouns}",
      t("plugins.contentNoun.plural.plugins"),
    ),
  ],
  [
    "the Players tab",
    "/communities/alpha/servers/s1#players",
    SERVER,
    t("players.noRead"),
  ],
  [
    "the Members tab",
    "/communities/alpha/settings",
    COMMUNITY,
    t("permissions.denied"),
  ],
  [
    "the Roles tab",
    "/communities/alpha/settings#roles",
    COMMUNITY,
    t("permissions.denied"),
  ],
  [
    "the Grants tab",
    "/communities/alpha/settings#grants",
    COMMUNITY,
    t("permissions.denied"),
  ],
  [
    "the Groups tab",
    "/communities/alpha/settings#groups",
    COMMUNITY,
    t("permissions.denied"),
  ],
  [
    "the Audit log tab",
    "/communities/alpha/settings#audit",
    COMMUNITY,
    t("permissions.denied"),
  ],
];

// What each page says while a read it needs is in flight.
function loadingOf(path: string): string {
  if (path.includes("/servers/new")) return t("auth.loading");
  if (path.includes("/servers/")) return t("serverDetail.loading");
  return t("communitySettings.loading");
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const fetchMock = vi.fn();
let restoreWs: () => void;

// A signed-in member of Alpha, whose permission set is answered by
// `permissions`. Everything else the pages read answers at once.
function serve(permissions: () => Promise<Response>) {
  fetchMock.mockImplementation((input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url === "/api/users/me")
      return Promise.resolve(
        jsonResponse({
          id: "u1",
          username: "member",
          email: "member@example.com",
          is_platform_admin: false,
        }),
      );
    if (url === "/api/communities")
      return Promise.resolve(jsonResponse([{ id: "alpha", name: "Alpha" }]));
    if (url === "/api/communities/alpha/me/permissions") return permissions();
    if (url === COMMUNITY)
      return Promise.resolve(jsonResponse({ id: "alpha", name: "Alpha" }));
    if (url === SERVER)
      return Promise.resolve(
        jsonResponse({
          id: "s1",
          community_id: "alpha",
          name: "survival",
          server_type: "paper",
          mc_edition: "java",
          mc_version: "1.21.6",
          game_port: 25565,
          desired_state: "stopped",
          observed_state: "stopped",
          observed_at: null,
          assigned_worker_id: null,
          crash_reason: null,
          crash_detail: null,
          crash_not_restarted: false,
          final_snapshot_refusal: null,
          final_snapshot_failure: null,
          final_snapshot_failed_worker_id: null,
          working_set_condition: null,
          config: {},
          slug: "survival",
          join_hostname: null,
          bedrock_address: null,
          bedrock_port: null,
        }),
      );
    if (url === "/api/meta") return Promise.resolve(jsonResponse(meta()));
    // The bootstrap session probe.
    return Promise.resolve(jsonResponse({ access_token: "fresh" }));
  });
}

function requested(url: string): boolean {
  return fetchMock.mock.calls.some((call) => String(call[0]) === url);
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  clearAccessToken();
  restoreWs = installMockWebSocket();
});

afterEach(() => {
  restoreWs();
  vi.unstubAllGlobals();
});

describe.each(PAGES)("%s", (_name, path, read, denial) => {
  it("shows loading while the permission set is pending, and the denial once a set without the permission loads", async () => {
    let answer!: (response: Response) => void;
    serve(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const { queryClient } = renderApp({ path });

    // Everything but the permission set has been answered and rendered.
    await waitFor(() => {
      expect(requested(read)).toBe(true);
      expect(queryClient.isFetching()).toBe(1);
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));

    expect(screen.getByText(loadingOf(path))).toBeInTheDocument();
    expect(screen.queryByText(denial)).not.toBeInTheDocument();

    answer(jsonResponse({ permissions: [], grants: [] }));
    expect(await screen.findByText(denial)).toBeInTheDocument();
  });

  it("shows a load error, not the denial, when the permission read fails", async () => {
    serve(() =>
      Promise.resolve(
        jsonResponse(
          { type: "about:blank", title: "Unavailable", status: 503 },
          503,
        ),
      ),
    );
    renderApp({ path });

    expect(
      await screen.findByText(t("permissions.loadError")),
    ).toBeInTheDocument();
    expect(screen.queryByText(denial)).not.toBeInTheDocument();

    // A retry that gets a set without the permission shows the denial.
    serve(() => Promise.resolve(jsonResponse({ permissions: [], grants: [] })));
    fireEvent.click(screen.getByRole("button", { name: t("common.retry") }));
    expect(await screen.findByText(denial)).toBeInTheDocument();
  });
});
