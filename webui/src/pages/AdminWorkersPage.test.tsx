import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { setLanguage, t } from "../i18n/index.ts";
import { apiEnumValues } from "../test/apiEnum.ts";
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

const ADMIN = {
  id: "u1",
  username: "admin",
  email: "admin@example.com",
  is_platform_admin: true,
};

// Pinned so the heartbeat-age fixtures and the relative-time assertions see one
// deterministic clock: a wall clock can cross the 5s→6s boundary between them
// under load.
const NOW = new Date("2026-01-01T00:00:00Z");

// worker-a: online (3 GiB / 4 cores, recent heartbeat), capped at 8.
// worker-b: draining, with no cap (max_servers 0).
const WORKERS = {
  workers: [
    {
      id: "worker-a",
      version: "0.9.2",
      status: "online",
      drained: false,
      assigned_count: 2,
      last_heartbeat_at: new Date(NOW.getTime() - 5_000).toISOString(),
      registered_at: NOW.toISOString(),
      capabilities: {
        drivers: ["container", "process"],
        max_servers: 8,
        resources: { cpu_cores: 4, memory_bytes: 3_221_225_472 },
      },
    },
    {
      id: "worker-b",
      version: "0.9.2",
      status: "draining",
      drained: true,
      assigned_count: 1,
      last_heartbeat_at: new Date(NOW.getTime() - 120_000).toISOString(),
      registered_at: NOW.toISOString(),
      capabilities: {
        drivers: ["container"],
        max_servers: 0,
        resources: { cpu_cores: 2, memory_bytes: 1_073_741_824 },
      },
    },
  ],
};

function methodOf(init: RequestInit | undefined): string {
  return (init?.method ?? "GET").toUpperCase();
}

// Wire a signed-in admin. `onDrain` is invoked for the drain/undrain calls so a
// case can assert the request shape or force an error; `workers` replaces the
// fleet list, and `apiVersion` is what GET /api/version reports.
function signedIn(
  onDrain?: (url: string, init: RequestInit | undefined) => Response,
  workers: unknown = WORKERS,
  apiVersion = "0.9.2",
) {
  fetchMock.mockImplementation(
    (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/users/me") return Promise.resolve(jsonResponse(ADMIN));
      if (url === "/api/communities")
        return Promise.resolve(jsonResponse([{ id: "c1", name: "Alpha" }]));
      if (url.endsWith("/me/permissions"))
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
      if (url === "/api/workers" && methodOf(init) === "GET")
        return Promise.resolve(jsonResponse(workers));
      if (url === "/api/version")
        return Promise.resolve(jsonResponse({ version: apiVersion }));
      if (/^\/api\/workers\/[^/]+\/drain$/.test(url) && onDrain !== undefined)
        return Promise.resolve(onDrain(url, init));
      return Promise.resolve(tokenResponse());
    },
  );
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  clearAccessToken();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("admin workers page", () => {
  it("renders the fleet with humanized bytes and heartbeat age", async () => {
    // Without fake timers, setSystemTime fakes only Date: it never advances,
    // while setTimeout stays real so findBy* and react-query still progress. A
    // clock that follows real time (shouldAdvanceTime) would render "6s ago"
    // once the render ran ≥500 ms late on a loaded host.
    vi.setSystemTime(NOW);

    signedIn();

    renderApp({ path: "/admin/workers" });

    expect(await screen.findByText("worker-a")).toBeInTheDocument();
    expect(screen.getByText("worker-b")).toBeInTheDocument();
    expect(
      screen.getByText(t("admin.overview.workersOnline")),
    ).toBeInTheDocument();
    expect(
      screen.getByText(t("admin.overview.workersDraining")),
    ).toBeInTheDocument();

    expect(screen.getByText("process")).toBeInTheDocument();

    expect(
      screen.getByText(`4${t("admin.workers.cpuCores")} · 3.0 GiB`),
    ).toBeInTheDocument();

    expect(screen.getByText("5s ago")).toBeInTheDocument();
    expect(screen.getByText("2m ago")).toBeInTheDocument();

    // max_servers 0 means no cap, so worker-b shows ∞ rather than "1 / 0".
    const rowOf = (id: string) => {
      const row = screen.getByText(id).closest("tr");
      if (row === null) throw new Error(`no row for ${id}`);
      return within(row);
    };
    expect(rowOf("worker-a").getByText("2 / 8")).toBeInTheDocument();
    expect(rowOf("worker-b").getByText("1 / ∞")).toBeInTheDocument();
    expect(rowOf("worker-b").queryByText("1 / 0")).not.toBeInTheDocument();
  });

  it("names each status the API defines in Japanese, and an unknown one as sent", async () => {
    const known = apiEnumValues("fleet/domain/entities.py", "WorkerStatus");
    signedIn(undefined, {
      workers: [...known, "retired"].map((status) => ({
        ...WORKERS.workers[0],
        id: `worker-${status}`,
        status,
      })),
    });
    setLanguage("ja");
    try {
      renderApp({ path: "/admin/workers" });

      await screen.findByText("worker-retired");
      const pillOf = (status: string) =>
        screen
          .getByText(`worker-${status}`)
          .closest("tr")
          ?.querySelector(".pill")?.textContent;
      for (const status of known) {
        expect(pillOf(status)).toMatch(
          /[\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Han}]/u,
        );
      }
      expect(pillOf("retired")).toBe("retired");
    } finally {
      setLanguage("en");
    }
  });

  it("shows the API's version and marks only a Worker on another release tag", async () => {
    // Only a release deploy stamps a bare tag, and it rebuilds every component.
    // A build of main reads <tag>-N-g<sha>, so after a selective rebuild either
    // side can be one: those pairs are one deployment and stay unmarked.
    const workerAt = (id: string, version: string) => ({
      ...WORKERS.workers[0],
      id,
      version,
    });
    const mark = t("admin.workers.otherRelease");
    const rowOf = (id: string) => {
      const row = screen.getByText(id).closest("tr");
      if (row === null) throw new Error(`no row for ${id}`);
      return within(row);
    };

    signedIn(
      undefined,
      {
        workers: [
          workerAt("w-older", "v0.1.0"),
          workerAt("w-same", "v0.2.0"),
          workerAt("w-main", "v0.1.0-3-g1a2b3c4"),
          workerAt("w-dev", "0.0.0-dev"),
        ],
      },
      "v0.2.0",
    );
    const first = renderApp({ path: "/admin/workers" });

    // The line and the table come from two requests: wait for both.
    expect(await screen.findByText("w-older")).toBeInTheDocument();
    expect(
      await screen.findByText(
        t("admin.workers.apiVersion", { version: "v0.2.0" }),
      ),
    ).toBeInTheDocument();
    expect(rowOf("w-older").getByText(mark)).toBeInTheDocument();
    for (const id of ["w-same", "w-main", "w-dev"]) {
      expect(rowOf(id).queryByText(mark)).not.toBeInTheDocument();
    }
    first.unmount();

    // The API's own version built from main: no Worker is marked against it.
    signedIn(
      undefined,
      { workers: [workerAt("w-older", "v0.1.0")] },
      "v0.2.0-0-g5d6e7f8",
    );
    renderApp({ path: "/admin/workers" });

    expect(await screen.findByText("w-older")).toBeInTheDocument();
    expect(
      await screen.findByText(
        t("admin.workers.apiVersion", { version: "v0.2.0-0-g5d6e7f8" }),
      ),
    ).toBeInTheDocument();
    expect(rowOf("w-older").queryByText(mark)).not.toBeInTheDocument();
  });

  it("drains an online worker after confirm with PUT /workers/{id}/drain", async () => {
    const calls: { url: string; method: string }[] = [];
    signedIn((url, init) => {
      calls.push({ url, method: methodOf(init) });
      return jsonResponse({ servers_stopped: 0 });
    });

    renderApp({ path: "/admin/workers" });

    const drainButton = await screen.findByRole("button", {
      name: t("admin.workers.drain"),
    });
    fireEvent.click(drainButton);

    const confirm = await screen.findByRole("button", {
      name: t("admin.workers.drainConfirm"),
    });
    fireEvent.click(confirm);

    await waitFor(() => {
      expect(calls).toContainEqual({
        url: "/api/workers/worker-a/drain",
        method: "PUT",
      });
    });
  });

  it("keeps another Worker's dialog open when the cancelled one is answered (#5678)", async () => {
    signedIn();
    const routed = fetchMock.getMockImplementation();
    let answer: (value: Response) => void = () => {};
    fetchMock.mockImplementation(
      (input: RequestInfo | URL, init?: RequestInit) =>
        String(input) === "/api/workers/worker-a/drain"
          ? new Promise<Response>((resolve) => {
              answer = resolve;
            })
          : routed?.(input, init),
    );
    renderApp({ path: "/admin/workers" });
    fireEvent.click(
      await screen.findByRole("button", { name: t("admin.workers.drain") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.workers.drainConfirm") }),
    );
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([url]) => String(url).endsWith("/drain")),
      ).toBe(true),
    );
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.workers.undrain") }),
    );
    answer(jsonResponse({ servers_stopped: 0 }));

    expect(
      await screen.findByText(t("admin.workers.drained")),
    ).toBeInTheDocument();
    expect(
      screen.getByText(t("admin.workers.undrainDialogBody")),
    ).toBeInTheDocument();
  });

  // A confirmation opens with what may be lost.
  it("opens the drain confirm dialog with the convergence warning", async () => {
    signedIn();

    renderApp({ path: "/admin/workers" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("admin.workers.drain") }),
    );

    const dialog = await screen.findByRole("dialog", {
      name: t("admin.workers.drainDialogTitle"),
    });
    expect(
      dialog
        .querySelector(".modal-body")
        ?.textContent?.startsWith(
          t("admin.workers.drainDialogConvergenceWarning.lead"),
        ),
    ).toBe(true);
    for (const key of [
      "admin.workers.drainDialogConvergenceWarning.connected",
      "admin.workers.drainDialogConvergenceWarning.keepUp",
    ] as const) {
      expect(within(dialog).getByText(t(key))).toBeInTheDocument();
    }
  });

  it("surfaces servers_stopped count in the success toast after drain", async () => {
    signedIn((_url, init) => {
      if ((init?.method ?? "GET").toUpperCase() === "PUT") {
        return jsonResponse({ servers_stopped: 3 });
      }
      return new Response(null, { status: 204 });
    });

    renderApp({ path: "/admin/workers" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("admin.workers.drain") }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("admin.workers.drainConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("admin.workers.drainedCount", { count: 3 })),
    ).toBeInTheDocument();
  });

  it("undrains a draining worker after confirm with DELETE /workers/{id}/drain", async () => {
    const calls: { url: string; method: string }[] = [];
    signedIn((url, init) => {
      calls.push({ url, method: methodOf(init) });
      return new Response(null, { status: 204 });
    });

    renderApp({ path: "/admin/workers" });

    const undrainButton = await screen.findByRole("button", {
      name: t("admin.workers.undrain"),
    });
    fireEvent.click(undrainButton);

    const confirm = await screen.findByRole("button", {
      name: t("admin.workers.undrainConfirm"),
    });
    fireEvent.click(confirm);

    await waitFor(() => {
      expect(calls).toContainEqual({
        url: "/api/workers/worker-b/drain",
        method: "DELETE",
      });
    });
  });

  it("offers Undrain for an offline drained worker and sends DELETE /workers/{id}/drain", async () => {
    // Liveness wins in `status`, so a drained Worker that went offline reads
    // `offline`; the row goes by the `drained` flag instead.
    const calls: { url: string; method: string }[] = [];
    signedIn(
      (url, init) => {
        calls.push({ url, method: methodOf(init) });
        return new Response(null, { status: 204 });
      },
      { workers: [{ ...WORKERS.workers[1], status: "offline" }] },
    );

    renderApp({ path: "/admin/workers" });

    const row = within(
      (await screen.findByText("worker-b")).closest("tr") as HTMLElement,
    );
    expect(
      row.getByText(t("admin.overview.workersOffline")),
    ).toBeInTheDocument();
    fireEvent.click(
      row.getByRole("button", { name: t("admin.workers.undrain") }),
    );

    fireEvent.click(
      await screen.findByRole("button", {
        name: t("admin.workers.undrainConfirm"),
      }),
    );

    await waitFor(() => {
      expect(calls).toEqual([
        { url: "/api/workers/worker-b/drain", method: "DELETE" },
      ]);
    });
    expect(row.getByText(t("admin.workers.drainedTag"))).toBeInTheDocument();
  });

  it("cancel dismisses the confirm without calling the endpoint", async () => {
    const calls: string[] = [];
    signedIn((url) => {
      calls.push(url);
      return new Response(null, { status: 204 });
    });

    renderApp({ path: "/admin/workers" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("admin.workers.drain") }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: t("common.cancel") }),
    );

    await waitFor(() => {
      expect(
        screen.queryByRole("button", { name: t("admin.workers.drainConfirm") }),
      ).not.toBeInTheDocument();
    });
    expect(calls).toHaveLength(0);
  });

  it("surfaces a toast error when drain fails", async () => {
    signedIn((_url) => new Response("nope", { status: 500 }));

    renderApp({ path: "/admin/workers" });

    fireEvent.click(
      await screen.findByRole("button", { name: t("admin.workers.drain") }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: t("admin.workers.drainConfirm"),
      }),
    );

    expect(
      await screen.findByText(t("admin.workers.drainError")),
    ).toBeInTheDocument();
  });

  it("shows the error state when the fleet list fails", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/users/me") return Promise.resolve(jsonResponse(ADMIN));
      if (url === "/api/communities")
        return Promise.resolve(jsonResponse([{ id: "c1", name: "Alpha" }]));
      if (url.endsWith("/me/permissions"))
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));
      if (url === "/api/workers")
        return Promise.resolve(
          new Response("nope", {
            status: 503,
            headers: { "content-type": "application/json" },
          }),
        );
      return Promise.resolve(tokenResponse());
    });

    renderApp({ path: "/admin/workers" });

    expect(
      await screen.findByText(t("admin.workers.loadError")),
    ).toBeInTheDocument();
  });
});
