import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { type Language, setLanguage, t } from "../i18n/index.ts";
import { renderApp } from "../test/render.tsx";

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

function errorResponse(status: number): Response {
  return new Response(JSON.stringify({ reason: "boom" }), {
    status,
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

const TYPES = { server_types: ["vanilla", "paper"] };
const VANILLA = { versions: ["1.21.4", "1.21.3", "1.20.6"] };
const PAPER = { versions: ["1.21.4", "1.21.1"] };
const JAR_POOL = { count: 14, total_bytes: 2_040_109_466 };
const GC_RESULT: components["schemas"]["JarPoolGcResponse"] = {
  scanned: 14,
  deleted: 3,
  freed_bytes: 432_013_312,
  failed: 0,
};

// The API's detail on a 409 store_not_owned, in the words of a foreign marker.
const STORE_NOT_OWNED_DETAIL =
  "jar-pool GC refused: the store owner marker mcsd-owner.json names installation a, but this database is installation b: the store belongs to another database (STORAGE.md Section 4.3)";

let calls: { url: string; method: string }[] = [];

interface MockOverrides {
  versionsError?: boolean;
  jarStatsError?: boolean;
  refreshError?: boolean;
  gcError?: boolean;
  gcStoreNotOwned?: boolean;
  gcFailed?: number;
}

function signedIn(overrides: MockOverrides = {}) {
  fetchMock.mockImplementation(
    (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ url, method });

      if (url === "/api/users/me") return Promise.resolve(jsonResponse(ADMIN));
      if (url === "/api/communities")
        return Promise.resolve(jsonResponse([{ id: "c1", name: "Alpha" }]));
      if (url.endsWith("/me/permissions"))
        return Promise.resolve(jsonResponse({ permissions: [], grants: [] }));

      if (url === "/api/versions" && method === "GET") {
        return Promise.resolve(
          overrides.versionsError ? errorResponse(503) : jsonResponse(TYPES),
        );
      }
      if (url === "/api/versions/vanilla")
        return Promise.resolve(jsonResponse(VANILLA));
      if (url === "/api/versions/paper")
        return Promise.resolve(jsonResponse(PAPER));

      if (url.startsWith("/api/versions/refresh")) {
        return Promise.resolve(
          overrides.refreshError
            ? errorResponse(500)
            : jsonResponse({ invalidated: ["vanilla", "paper"] }),
        );
      }

      if (url === "/api/versions/jar-pool/stats") {
        return Promise.resolve(
          overrides.jarStatsError ? errorResponse(503) : jsonResponse(JAR_POOL),
        );
      }
      if (url === "/api/versions/jar-pool/gc") {
        if (overrides.gcStoreNotOwned) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                reason: "store_not_owned",
                detail: STORE_NOT_OWNED_DETAIL,
              }),
              {
                status: 409,
                headers: { "content-type": "application/problem+json" },
              },
            ),
          );
        }
        return Promise.resolve(
          overrides.gcError
            ? errorResponse(500)
            : jsonResponse({ ...GC_RESULT, failed: overrides.gcFailed ?? 0 }),
        );
      }

      return Promise.resolve(tokenResponse());
    },
  );
}

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  calls = [];
  clearAccessToken();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("admin versions catalog", () => {
  it("renders each type with its version count and latest", async () => {
    signedIn();

    renderApp({ path: "/admin/versions" });

    const vanillaRow = (await screen.findByText("vanilla")).closest("tr");
    if (vanillaRow === null) throw new Error("no vanilla row");
    // The per-type version lists load after the type list.
    expect(await within(vanillaRow).findByText("3")).toBeInTheDocument();
    expect(within(vanillaRow).getByText("1.21.4")).toBeInTheDocument();

    const paperRow = screen.getByText("paper").closest("tr");
    if (paperRow === null) throw new Error("no paper row");
    expect(within(paperRow).getByText("2")).toBeInTheDocument();
  });

  it("refreshes all catalogs with no server_type query", async () => {
    signedIn();

    renderApp({ path: "/admin/versions" });

    const button = await screen.findByRole("button", {
      name: t("admin.versions.refreshAll"),
    });
    fireEvent.click(button);

    await waitFor(() => {
      expect(
        calls.some(
          (c) => c.method === "POST" && c.url === "/api/versions/refresh",
        ),
      ).toBe(true);
    });
    expect(
      await screen.findByText(t("admin.versions.refreshedAll")),
    ).toBeInTheDocument();
  });

  it("refreshes a single type with its server_type query", async () => {
    signedIn();

    renderApp({ path: "/admin/versions" });

    const paperRow = (await screen.findByText("paper")).closest("tr");
    if (paperRow === null) throw new Error("no paper row");
    fireEvent.click(
      within(paperRow).getByRole("button", {
        name: t("admin.versions.refresh"),
      }),
    );

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.method === "POST" &&
            c.url === "/api/versions/refresh?server_type=paper",
        ),
      ).toBe(true);
    });
    expect(
      await screen.findByText(
        t("admin.versions.refreshedOne", { type: "paper" }),
      ),
    ).toBeInTheDocument();
  });

  it("shows the error state when the type catalog fails to load", async () => {
    signedIn({ versionsError: true });

    renderApp({ path: "/admin/versions" });

    expect(
      await screen.findByText(t("admin.versions.loadError")),
    ).toBeInTheDocument();
  });

  it("surfaces an error toast when a refresh fails", async () => {
    signedIn({ refreshError: true });

    renderApp({ path: "/admin/versions" });

    const button = await screen.findByRole("button", {
      name: t("admin.versions.refreshAll"),
    });
    fireEvent.click(button);

    expect(
      await screen.findByText(t("admin.versions.refreshError")),
    ).toBeInTheDocument();
  });
});

describe("admin versions JAR pool", () => {
  it("displays the pool count and humanized size", async () => {
    signedIn();

    renderApp({ path: "/admin/versions" });

    const poolHeading = await screen.findByRole("heading", {
      name: t("admin.versions.jarPool"),
    });
    const poolCard = poolHeading.closest<HTMLElement>(".jar-pool");
    if (poolCard === null) throw new Error("no jar-pool card");
    // Stats load after the heading renders.
    expect(await within(poolCard).findByText("14")).toBeInTheDocument();
    expect(within(poolCard).getByText("1.9 GiB")).toBeInTheDocument();
  });

  it("runs GC after confirmation and reports reclaimed bytes", async () => {
    signedIn();

    renderApp({ path: "/admin/versions" });

    const gcButton = await screen.findByRole("button", {
      name: t("admin.versions.gc"),
    });
    fireEvent.click(gcButton);

    fireEvent.click(
      screen.getByRole("button", {
        name: t("admin.versions.gcDialog.confirm"),
      }),
    );

    await waitFor(() => {
      expect(
        calls.some(
          (c) => c.method === "POST" && c.url === "/api/versions/jar-pool/gc",
        ),
      ).toBe(true);
    });
    expect(
      await screen.findByText(
        t("admin.versions.gcDone", { bytes: "412.0 MiB", count: 3 }),
      ),
    ).toBeInTheDocument();
  });

  it("surfaces an error toast when GC fails", async () => {
    signedIn({ gcError: true });

    renderApp({ path: "/admin/versions" });

    const gcButton = await screen.findByRole("button", {
      name: t("admin.versions.gc"),
    });
    fireEvent.click(gcButton);
    fireEvent.click(
      screen.getByRole("button", {
        name: t("admin.versions.gcDialog.confirm"),
      }),
    );

    expect(
      await screen.findByText(t("admin.versions.gcError")),
    ).toBeInTheDocument();
  });

  // A refused GC deleted nothing, and the generic message would hide why and
  // what settles it. The API's detail says which refusal it was.
  it.each<Language>(["en", "ja"])(
    "explains a GC refused as store_not_owned (%s)",
    async (language) => {
      signedIn({ gcStoreNotOwned: true });
      setLanguage(language);
      try {
        renderApp({ path: "/admin/versions" });

        fireEvent.click(
          await screen.findByRole("button", { name: t("admin.versions.gc") }),
        );
        fireEvent.click(
          screen.getByRole("button", {
            name: t("admin.versions.gcDialog.confirm"),
          }),
        );

        // A text query reads the message's line breaks as spaces.
        const alert = (
          await screen.findByText(
            t("admin.versions.gcStoreNotOwned").replaceAll("\n", " "),
          )
        ).closest<HTMLElement>('[role="alert"]');
        if (alert === null) throw new Error("no alert toast");
        expect(
          within(alert).getByText(STORE_NOT_OWNED_DETAIL),
        ).toBeInTheDocument();
        expect(
          screen.queryByText(t("admin.versions.gcError")),
        ).not.toBeInTheDocument();
      } finally {
        setLanguage("en");
      }
    },
  );

  it.each<[Language, Language]>([
    ["en", "ja"],
    ["ja", "en"],
  ])(
    "keeps the language of an error raised in %s after a switch to %s",
    async (raisedIn, switchedTo) => {
      signedIn({ gcStoreNotOwned: true });
      setLanguage(raisedIn);
      try {
        renderApp({ path: "/admin/versions" });

        fireEvent.click(
          await screen.findByRole("button", { name: t("admin.versions.gc") }),
        );
        fireEvent.click(
          screen.getByRole("button", {
            name: t("admin.versions.gcDialog.confirm"),
          }),
        );
        // A text query reads the message's line breaks as spaces.
        const message = await screen.findByText(
          t("admin.versions.gcStoreNotOwned").replaceAll("\n", " "),
        );

        act(() => setLanguage(switchedTo));

        expect(message).toBeInTheDocument();
        expect(document.documentElement.lang).toBe(switchedTo);
        expect(message.closest<HTMLElement>("[lang]")?.lang).toBe(raisedIn);
        expect(screen.getByText(STORE_NOT_OWNED_DETAIL).lang).toBe("en");
      } finally {
        act(() => setLanguage("en"));
      }
    },
  );

  // A pass that skipped JARs whose delete failed is not a plain success. The
  // toast tone for a partial success is an error's, as on the Files tab's bulk
  // actions.
  it.each<Language>(["en", "ja"])(
    "warns with the count of JARs a GC could not delete (%s)",
    async (language) => {
      signedIn({ gcFailed: 2 });
      setLanguage(language);
      try {
        renderApp({ path: "/admin/versions" });

        fireEvent.click(
          await screen.findByRole("button", { name: t("admin.versions.gc") }),
        );
        fireEvent.click(
          screen.getByRole("button", {
            name: t("admin.versions.gcDialog.confirm"),
          }),
        );

        const message = await screen.findByText(
          t("admin.versions.gcDoneWithFailures", {
            bytes: "412.0 MiB",
            count: 3,
            failed: 2,
          }),
        );
        expect(message.closest('[role="alert"]')).not.toBeNull();
      } finally {
        setLanguage("en");
      }
    },
  );

  it("shows the error state when the JAR pool stats fail to load", async () => {
    signedIn({ jarStatsError: true });

    renderApp({ path: "/admin/versions" });

    // The pool card renders its own load error, apart from the catalog.
    const poolHeading = await screen.findByRole("heading", {
      name: t("admin.versions.jarPool"),
    });
    const poolCard = poolHeading.closest<HTMLElement>(".jar-pool");
    if (poolCard === null) throw new Error("no jar-pool card");
    expect(
      await within(poolCard).findByText(t("admin.versions.loadError")),
    ).toBeInTheDocument();
  });
});
