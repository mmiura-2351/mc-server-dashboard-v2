import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { t } from "../i18n/index.ts";
import { renderApp } from "../test/render.tsx";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function problemResponse(reason: string, status: number): Response {
  return new Response(
    JSON.stringify({
      type: `urn:mcsd:error:${reason}`,
      title: reason,
      status,
      reason,
    }),
    { status, headers: { "content-type": "application/problem+json" } },
  );
}

function tokenResponse(): Response {
  return jsonResponse({
    access_token: "fresh",
    token_type: "bearer",
  });
}

const fetchMock = vi.fn();

const ADMIN = {
  id: "u1",
  username: "admin",
  email: "admin@example.com",
  is_platform_admin: true,
};

// The membership-scoped switcher list (CommunityResponse: {id, name}).
const SWITCHER_COMMUNITIES = [{ id: "c1", name: "Sakura SMP" }];

// The admin-wide list (AdminCommunityResponse: id/name/created_at/counts).
const ADMIN_COMMUNITIES = {
  total: 2,
  limit: 50,
  offset: 0,
  communities: [
    {
      id: "c1",
      name: "Sakura SMP",
      created_at: new Date().toISOString(),
      member_count: 5,
      server_count: 3,
    },
    {
      id: "c2",
      name: "Dev Playground",
      created_at: new Date().toISOString(),
      member_count: 1,
      server_count: 0,
    },
  ],
};

const USERS = {
  total: 2,
  limit: 50,
  offset: 0,
  users: [
    {
      id: "u1",
      username: "admin",
      email: "admin@example.com",
      active: true,
      is_platform_admin: true,
      created_at: new Date().toISOString(),
    },
    {
      id: "u2",
      username: "alice",
      email: "alice@example.com",
      active: true,
      is_platform_admin: false,
      created_at: new Date().toISOString(),
    },
  ],
};

function method(input: RequestInfo | URL, init?: RequestInit): string {
  if (typeof input !== "string" && "method" in input) {
    return (input.method ?? "GET").toUpperCase();
  }
  return (init?.method ?? "GET").toUpperCase();
}

// Common dispatch for the supporting endpoints (me, switcher list, permissions,
// users). Page-specific routes are layered on by each test before this.
function baseRoute(url: string): Response | undefined {
  if (url === "/api/users/me") return jsonResponse(ADMIN);
  if (url === "/api/communities") return jsonResponse(SWITCHER_COMMUNITIES);
  if (url.endsWith("/me/permissions"))
    return jsonResponse({ permissions: [], grants: [] });
  if (url.startsWith("/api/admin/users")) return jsonResponse(USERS);
  return undefined;
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  clearAccessToken();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("admin communities list", () => {
  it("lists every community (incl. non-member) with its counts, from /admin/communities", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities" });

    expect(
      await screen.findByRole("heading", { name: t("page.adminCommunities") }),
    ).toBeInTheDocument();
    const table = await screen.findByRole("table");
    // "Dev Playground" (c2) is NOT in the membership-scoped switcher list, so
    // its presence proves the page reads the admin-wide endpoint.
    expect(within(table).getByText("Dev Playground")).toBeInTheDocument();
    expect(within(table).getByText("c2")).toBeInTheDocument();
    expect(within(table).getByText("5")).toBeInTheDocument();
    expect(within(table).getByText("3")).toBeInTheDocument();
    expect(within(table).getByText("c2").closest("td")).toHaveAttribute(
      "title",
      "c2",
    );
  });
});

describe("admin communities paging", () => {
  it("moves from a page past the last one to the last one (#5680)", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(
          jsonResponse(
            url.includes("offset=0")
              ? { ...ADMIN_COMMUNITIES, total: 50 }
              : { ...ADMIN_COMMUNITIES, total: 50, communities: [] },
          ),
        );
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities?offset=50" });

    expect(await screen.findByText("Dev Playground")).toBeInTheDocument();
  });
});

describe("admin communities delete", () => {
  it("deletes a community via DELETE /communities/{cid} after typed confirm and refetches", async () => {
    let deleted: string | undefined;
    let adminListCalls = 0;
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url.startsWith("/api/admin/communities")) {
          adminListCalls += 1;
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        }
        if (url.startsWith("/api/communities/") && m === "DELETE") {
          deleted = url;
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    const callsBefore = adminListCalls;
    const row = within(table).getByText("Dev Playground").closest("tr");
    if (row === null) throw new Error("row not found");
    fireEvent.click(
      within(row).getByRole("button", { name: t("admin.communities.delete") }),
    );

    const dialog = await screen.findByRole("dialog");
    // Typed-confirm: the destructive button stays disabled until the exact name.
    const confirm = within(dialog).getByRole("button", {
      name: t("admin.communities.deleteConfirm"),
    });
    expect(confirm).toBeDisabled();
    fireEvent.change(within(dialog).getByRole("textbox"), {
      target: { value: "Dev Playground" },
    });
    expect(confirm).not.toBeDisabled();
    fireEvent.click(confirm);

    await waitFor(() => {
      expect(deleted).toBe("/api/communities/c2");
    });
    await waitFor(() => {
      expect(adminListCalls).toBeGreaterThan(callsBefore);
    });
  });

  it("treats a 404 (already gone) as success and refetches without an error toast", async () => {
    let adminListCalls = 0;
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url.startsWith("/api/admin/communities")) {
          adminListCalls += 1;
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        }
        if (url.startsWith("/api/communities/") && m === "DELETE") {
          return Promise.resolve(problemResponse("not_found", 404));
        }
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    const callsBefore = adminListCalls;
    const row = within(table).getByText("Dev Playground").closest("tr");
    if (row === null) throw new Error("row not found");
    fireEvent.click(
      within(row).getByRole("button", { name: t("admin.communities.delete") }),
    );

    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), {
      target: { value: "Dev Playground" },
    });
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("admin.communities.deleteConfirm"),
      }),
    );

    // 404 means the community is already gone, so it reads as a success.
    expect(
      await screen.findByText(t("admin.communities.deleted")),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(adminListCalls).toBeGreaterThan(callsBefore);
    });
    expect(
      screen.queryByText(t("admin.communities.deleteError")),
    ).not.toBeInTheDocument();
  });

  it("explains a delete refused because the community has gained servers since the list was read", async () => {
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url.startsWith("/api/admin/communities")) {
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        }
        if (url.startsWith("/api/communities/") && m === "DELETE") {
          return Promise.resolve(problemResponse("community_has_servers", 409));
        }
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    // Listed with no server, so the delete is offered; the API still refuses.
    const row = within(table).getByText("Dev Playground").closest("tr");
    if (row === null) throw new Error("row not found");
    fireEvent.click(
      within(row).getByRole("button", { name: t("admin.communities.delete") }),
    );

    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), {
      target: { value: "Dev Playground" },
    });
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("admin.communities.deleteConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("admin.communities.deleteHasServers")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("admin.communities.deleteError")),
    ).not.toBeInTheDocument();
  });
});

// The admin cleanup listing of c1 (AdminServerResponse).
const C1_SERVERS = [
  {
    id: "s1",
    name: "survival",
    desired_state: "running",
    observed_state: "running",
    worker_assigned: true,
  },
  {
    id: "s2",
    name: "creative",
    desired_state: "stopped",
    observed_state: "stopped",
    worker_assigned: false,
  },
];

function rowOf(container: HTMLElement, text: string): HTMLElement {
  const row = within(container).getByText(text).closest("tr");
  if (row === null) throw new Error(`row ${text} not found`);
  return row;
}

describe("admin communities server cleanup (#3275)", () => {
  it("holds the delete of a community that still has servers, and says why", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    const withServers = within(rowOf(table, "Sakura SMP")).getByRole("button", {
      name: t("admin.communities.delete"),
    });
    expect(withServers).toBeDisabled();
    expect(withServers).toHaveAccessibleDescription(
      t("admin.communities.deleteNeedsEmpty"),
    );
    expect(
      within(rowOf(table, "Dev Playground")).getByRole("button", {
        name: t("admin.communities.delete"),
      }),
    ).not.toBeDisabled();
    expect(
      within(rowOf(table, "Dev Playground")).queryByRole("button", {
        name: t("admin.communities.servers"),
      }),
    ).not.toBeInTheDocument();
  });

  it("lists a community's servers from the admin route and stops one there", async () => {
    let stopped: string | undefined;
    let serverListCalls = 0;
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url === "/api/admin/communities/c1/servers") {
          serverListCalls += 1;
          return Promise.resolve(jsonResponse(C1_SERVERS));
        }
        if (url.endsWith("/stop") && m === "POST") {
          stopped = url;
          return Promise.resolve(
            jsonResponse({ ...C1_SERVERS[0], desired_state: "stopped" }),
          );
        }
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("survival");
    const running = rowOf(dialog, "survival");
    const stoppedRow = rowOf(dialog, "creative");
    expect(
      within(running).getByText(t("dashboard.state.running")),
    ).toBeInTheDocument();
    // A running server a Worker holds is stopped first; it cannot be deleted.
    expect(
      within(running).getByRole("button", { name: t("serverDetail.delete") }),
    ).toBeDisabled();
    expect(
      within(stoppedRow).getByRole("button", { name: t("dashboard.stop") }),
    ).toBeDisabled();

    const callsBefore = serverListCalls;
    fireEvent.click(
      within(running).getByRole("button", { name: t("dashboard.stop") }),
    );

    await waitFor(() => {
      expect(stopped).toBe("/api/admin/communities/c1/servers/s1/stop");
    });
    await waitFor(() => {
      expect(serverListCalls).toBeGreaterThan(callsBefore);
    });
  });

  // A server held because a host found its world damaged: the row names that
  // Worker, and Clear sends the admin route.
  it("shows a held server's Worker and clears the hold through the admin route", async () => {
    let cleared: string | undefined;
    let serverListCalls = 0;
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === "/api/admin/communities/c1/servers") {
          serverListCalls += 1;
          return Promise.resolve(
            jsonResponse([
              C1_SERVERS[0],
              { ...C1_SERVERS[1], working_set_torn_worker_id: "w-torn" },
            ]),
          );
        }
        if (
          url.endsWith("/clear-torn-working-set") &&
          method(input, init) === "POST"
        ) {
          cleared = url;
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("creative");
    const held = rowOf(dialog, "creative");
    expect(
      within(held).getByText(
        t("admin.communities.tornHeld", { worker: "w-torn" }),
      ),
    ).toBeInTheDocument();
    // A server nothing holds offers no clear.
    expect(
      within(rowOf(dialog, "survival")).queryByRole("button", {
        name: t("admin.communities.tornClear"),
      }),
    ).not.toBeInTheDocument();

    const callsBefore = serverListCalls;
    fireEvent.click(
      within(held).getByRole("button", {
        name: t("admin.communities.tornClear"),
      }),
    );

    await waitFor(() => {
      expect(cleared).toBe(
        "/api/admin/communities/c1/servers/s2/clear-torn-working-set",
      );
    });
    await waitFor(() => {
      expect(serverListCalls).toBeGreaterThan(callsBefore);
    });
  });

  // A non-member admin cannot open the server's page, so the toast does not
  // send them there.
  it("names what a non-member admin can do when a held server's stop is refused", async () => {
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/stop") && method(input, init) === "POST")
          return Promise.resolve(
            problemResponse("final_snapshot_refused", 409),
          );
        if (url === "/api/admin/communities/c1/servers")
          return Promise.resolve(
            jsonResponse([{ ...C1_SERVERS[1], worker_assigned: true }]),
          );
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("creative");
    fireEvent.click(
      within(rowOf(dialog, "creative")).getByRole("button", {
        name: t("dashboard.stop"),
      }),
    );

    const toast = await screen.findByRole("alert");
    expect(toast).not.toHaveTextContent("server's page");
    expect(toast).toHaveTextContent(
      t("admin.communities.stopFinalSnapshotRefused"),
    );
  });

  // A retry of the held server's snapshot whose Worker session ends answers a
  // bare not_connected 503, with no detail: only the listed refusal shows the
  // server held, and a stop again releases nothing.
  it("words a held server's stop whose Worker went offline as held", async () => {
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/stop") && method(input, init) === "POST")
          return Promise.resolve(
            new Response(
              JSON.stringify({
                type: "urn:mcsd:error:worker_unavailable",
                title: "worker_unavailable",
                status: 503,
                reason: "worker_unavailable",
                worker_state: "not_connected",
              }),
              {
                status: 503,
                headers: { "content-type": "application/problem+json" },
              },
            ),
          );
        if (url === "/api/admin/communities/c1/servers")
          return Promise.resolve(
            jsonResponse([
              {
                ...C1_SERVERS[1],
                worker_assigned: true,
                final_snapshot_refusal: "busy",
              },
            ]),
          );
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("creative");
    fireEvent.click(
      within(rowOf(dialog, "creative")).getByRole("button", {
        name: t("dashboard.stop"),
      }),
    );

    // The matcher reads the message's line breaks as spaces.
    expect(await screen.findByRole("alert")).toHaveTextContent(
      t("dashboard.lifecycle.stopHeldWorkerOffline").replaceAll("\n", " "),
    );
  });

  // A refused stop names its server, and the same refusal of another server is
  // a toast of its own, as on the member pages (WEBUI_SPEC.md 7.4).
  it("names each server in its refused stop's toast, one toast per server", async () => {
    const stops: string[] = [];
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/stop") && method(input, init) === "POST") {
          stops.push(url);
          return Promise.resolve(problemResponse("worker_unavailable", 503));
        }
        if (url === "/api/admin/communities/c1/servers")
          return Promise.resolve(
            jsonResponse([
              C1_SERVERS[0],
              {
                ...C1_SERVERS[1],
                desired_state: "running",
                observed_state: "running",
                worker_assigned: true,
              },
            ]),
          );
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("survival");
    for (const name of ["survival", "creative"]) {
      fireEvent.click(
        within(rowOf(dialog, name)).getByRole("button", {
          name: t("dashboard.stop"),
        }),
      );
    }

    await waitFor(() => {
      expect(stops).toEqual([
        "/api/admin/communities/c1/servers/s1/stop",
        "/api/admin/communities/c1/servers/s2/stop",
      ]);
    });
    await waitFor(() => {
      expect(screen.getAllByRole("alert")).toHaveLength(2);
    });
    const message = t("dashboard.lifecycle.stopUnconfirmed");
    expect(
      screen.getAllByRole("alert").map((toast) => toast.textContent),
    ).toEqual(
      expect.arrayContaining(
        ["survival", "creative"].map((server) =>
          expect.stringContaining(
            t("common.toastAboutServer", { server, message }),
          ),
        ),
      ),
    );
  });

  // A running intent no Worker has taken yet, as when its Worker is offline:
  // the API refuses the delete (409 server_not_stopped), so Delete is held with
  // the reason, as in the server's danger zone.
  it("holds Delete with the reason under a running intent with no Worker", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/admin/communities/c1/servers")
        return Promise.resolve(
          jsonResponse([{ ...C1_SERVERS[1], desired_state: "running" }]),
        );
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("creative");
    const remove = within(rowOf(dialog, "creative")).getByRole("button", {
      name: t("serverDetail.delete"),
    });
    expect(remove).toBeDisabled();
    expect(remove).toHaveAccessibleDescription(
      t("serverDetail.danger.deleteNotAtRest"),
    );
  });

  it("deletes a stopped server after the typed confirm and refreshes the counts", async () => {
    let deleted: string | undefined;
    let adminListCalls = 0;
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url === "/api/admin/communities/c1/servers")
          return Promise.resolve(jsonResponse(C1_SERVERS));
        if (
          url.startsWith("/api/admin/communities/c1/servers/") &&
          m === "DELETE"
        ) {
          deleted = url;
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.startsWith("/api/admin/communities")) {
          adminListCalls += 1;
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        }
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("creative");
    const callsBefore = adminListCalls;
    fireEvent.click(
      within(rowOf(dialog, "creative")).getByRole("button", {
        name: t("serverDetail.delete"),
      }),
    );

    const confirmDialog = await screen.findByRole("dialog", {
      name: t("serverDetail.delete.dialogTitle"),
    });
    const confirm = within(confirmDialog).getByRole("button", {
      name: t("serverDetail.delete.confirm"),
    });
    expect(confirm).toBeDisabled();
    fireEvent.change(within(confirmDialog).getByRole("textbox"), {
      target: { value: "creative" },
    });
    fireEvent.click(confirm);

    await waitFor(() => {
      expect(deleted).toBe("/api/admin/communities/c1/servers/s2");
    });
    expect(
      await screen.findByText(t("serverDetail.deleted")),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(adminListCalls).toBeGreaterThan(callsBefore);
    });
  });

  it("holds a server's Delete natively disabled once the focus moves on in the dialog (#5874)", async () => {
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (method(input, init) === "DELETE") return new Promise(() => {});
        if (url === "/api/admin/communities/c1/servers")
          return Promise.resolve(jsonResponse(C1_SERVERS));
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );
    renderApp({ path: "/admin/communities" });
    const table = await screen.findByRole("table");
    fireEvent.click(
      within(rowOf(table, "Sakura SMP")).getByRole("button", {
        name: t("admin.communities.servers"),
      }),
    );
    const dialog = await screen.findByRole("dialog", {
      name: t("admin.communities.serversTitle", { name: "Sakura SMP" }),
    });
    await within(dialog).findByText("creative");
    const remove = within(rowOf(dialog, "creative")).getByRole("button", {
      name: t("serverDetail.delete"),
    });
    remove.focus();
    fireEvent.click(remove);
    const confirmDialog = await screen.findByRole("dialog", {
      name: t("serverDetail.delete.dialogTitle"),
    });
    fireEvent.change(within(confirmDialog).getByRole("textbox"), {
      target: { value: "creative" },
    });
    fireEvent.click(
      within(confirmDialog).getByRole("button", {
        name: t("serverDetail.delete.confirm"),
      }),
    );

    // The confirm hands the focus back to the Delete it opened from.
    await waitFor(() => expect(remove).toHaveAttribute("aria-disabled"));
    expect(remove).toHaveFocus();

    act(() =>
      within(dialog)
        .getByRole("button", { name: t("common.close") })
        .focus(),
    );
    expect(remove).toBeDisabled();
  });
});

describe("admin communities owner picker", () => {
  it("requests the user list with the API max page size", async () => {
    let usersUrl: string | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
      if (url.startsWith("/api/admin/users")) {
        usersUrl = url;
        return Promise.resolve(jsonResponse(USERS));
      }
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities" });

    await screen.findByRole("table");
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.communities.provision") }),
    );
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("option", { name: /alice/ });

    const params = new URL(usersUrl ?? "", "http://localhost").searchParams;
    expect(params.get("limit")).toBe("100");
    expect(params.get("offset")).toBe("0");
  });

  it("warns that the picker is truncated when more users exist than one page", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
      if (url.startsWith("/api/admin/users"))
        return Promise.resolve(jsonResponse({ ...USERS, total: 150 }));
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities" });

    await screen.findByRole("table");
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.communities.provision") }),
    );
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("option", { name: /alice/ });

    expect(
      within(dialog).getByText(
        t("admin.communities.usersTruncated", { n: 2, total: 150 }),
      ),
    ).toBeInTheDocument();
  });

  it("does not warn when the whole user list fits in one page", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/api/admin/communities"))
        return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
      return Promise.resolve(baseRoute(url) ?? tokenResponse());
    });

    renderApp({ path: "/admin/communities" });

    await screen.findByRole("table");
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.communities.provision") }),
    );
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("option", { name: /alice/ });

    // Match the hint's static tail, after its last placeholder.
    const truncatedTail = t("admin.communities.usersTruncated")
      .split("}")
      .pop();
    if (truncatedTail === undefined) throw new Error("no tail");
    expect(
      within(dialog).queryByText(truncatedTail, { exact: false }),
    ).not.toBeInTheDocument();
  });
});

describe("admin communities provisioning", () => {
  it("sends name + owner_user_id and invalidates the communities list", async () => {
    let adminListCalls = 0;
    let provisionBody: unknown;
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url.startsWith("/api/admin/communities")) {
          adminListCalls += 1;
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        }
        if (url === "/api/communities" && m === "POST") {
          provisionBody = JSON.parse(init?.body as string);
          return Promise.resolve(
            jsonResponse({ id: "c3", name: "Winter 2026" }, 201),
          );
        }
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    await screen.findByRole("table");
    const callsBefore = adminListCalls;

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.communities.provision") }),
    );
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("option", { name: /alice/ });
    fireEvent.change(
      within(dialog).getByLabelText(t("admin.communities.nameLabel")),
      { target: { value: "Winter 2026" } },
    );
    fireEvent.change(
      within(dialog).getByLabelText(t("admin.communities.ownerLabel")),
      { target: { value: "u2" } },
    );
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("admin.communities.provisionSubmit"),
      }),
    );

    await waitFor(() => {
      expect(provisionBody).toEqual({
        name: "Winter 2026",
        owner_user_id: "u2",
      });
    });
    await waitFor(() => {
      expect(adminListCalls).toBeGreaterThan(callsBefore);
    });
  });

  it("keeps a second dialog open when the cancelled one is answered (#5678)", async () => {
    let answer: (value: Response) => void = () => {};
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        if (url === "/api/communities" && method(input, init) === "POST")
          return new Promise<Response>((resolve) => {
            answer = resolve;
          });
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );
    renderApp({ path: "/admin/communities" });
    const provision = await screen.findByRole("button", {
      name: t("admin.communities.provision"),
    });
    const name = () => screen.getByLabelText(t("admin.communities.nameLabel"));
    fireEvent.click(provision);
    fireEvent.change(name(), { target: { value: "First" } });
    await screen.findByRole("option", { name: /alice/ });
    fireEvent.change(screen.getByLabelText(t("admin.communities.ownerLabel")), {
      target: { value: "u2" },
    });
    fireEvent.click(
      screen.getByRole("button", {
        name: t("admin.communities.provisionSubmit"),
      }),
    );
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([input, init]) =>
            String(input) === "/api/communities" &&
            method(input, init) === "POST",
        ),
      ).toBe(true),
    );
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(provision);
    fireEvent.change(name(), { target: { value: "Second" } });
    answer(jsonResponse({ id: "c9", name: "First" }, 201));

    expect(
      await screen.findByText(t("admin.communities.provisioned")),
    ).toBeInTheDocument();
    expect(name()).toHaveValue("Second");
  });

  it("surfaces a name conflict inline without closing the dialog", async () => {
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const m = method(input, init);
        if (url.startsWith("/api/admin/communities"))
          return Promise.resolve(jsonResponse(ADMIN_COMMUNITIES));
        if (url === "/api/communities" && m === "POST")
          return Promise.resolve(problemResponse("name_taken", 409));
        return Promise.resolve(baseRoute(url) ?? tokenResponse());
      },
    );

    renderApp({ path: "/admin/communities" });

    await screen.findByRole("table");
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.communities.provision") }),
    );
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByRole("option", { name: /alice/ });
    fireEvent.change(
      within(dialog).getByLabelText(t("admin.communities.nameLabel")),
      { target: { value: "Sakura SMP" } },
    );
    fireEvent.change(
      within(dialog).getByLabelText(t("admin.communities.ownerLabel")),
      { target: { value: "u2" } },
    );
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("admin.communities.provisionSubmit"),
      }),
    );

    expect(
      await within(dialog).findByText(t("admin.communities.errNameTaken")),
    ).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
